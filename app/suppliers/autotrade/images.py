from io import BytesIO
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

from django.db import transaction
from django.core.files.base import ContentFile

from PIL import Image
from httpx import Client, Timeout

from catalog.models import Picture, Product


AUTOTRADE_SOURCE = 'autotrade'


class ImageDownloadError(RuntimeError):
    """Не удалось подготовить полный комплект изображений товара"""


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    url: str
    filename: str
    content: bytes


class ImageHTTPClient:
    def __init__(self):
        self.client = Client(timeout=Timeout(timeout=30), follow_redirects=True)

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def request_bytes(self, url: str) -> bytes:
        response = self.client.get(url)
        response.raise_for_status()
        return response.content


def remove_autotrade_watermark(url: str) -> str:
    parsed_url = urlparse(url)
    path = parsed_url.path.replace('/wm/', '/', 1)
    return urlunparse(parsed_url._replace(path=path))


def _filename_from_url(url: str, position: int) -> str:
    path: str = urlparse(url).path
    suffix: str = ''
    if '.' in path:
        suffix = path.rsplit('.', maxsplit=1)[-1].lower()

    if suffix not in {'jpg', 'jpeg', 'png', 'webp', 'avif', 'heic', 'heif'}:
        suffix = 'jpg'

    return f'autotrade-{position}.{suffix}'


def _validate_image(content: bytes, url: str) -> None:
    try:
        image = Image.open(BytesIO(content))
        image.verify()
        image.close()
    except Exception as exc:
        raise ImageDownloadError(f'Некорректное изображение: {url}') from exc


def download_images(*, http_client, image_urls: list[str]) -> list[DownloadedImage]:
    """Сначала скачиваем все фото, чтобы не удалять старые при частичной ошибке"""

    if not image_urls:
        raise ImageDownloadError('Нет ссылок на изображения')

    images: list[DownloadedImage] = []
    for position, url in enumerate(image_urls, start=1):
        new_url: str = remove_autotrade_watermark(url)
        try:
            content: bytes = http_client.request_bytes(new_url)
        except Exception as exc:
            raise ImageDownloadError(f'Не удалось скачать изображение: {new_url}') from exc

        _validate_image(content=content, url=new_url)
        images.append(
            DownloadedImage(
                url=new_url,
                filename=_filename_from_url(url=new_url, position=position),
                content=content,
            ),
        )

    return images


@transaction.atomic
def replace_product_pictures(*, product: Product, images: list[DownloadedImage]) -> int:
    """Заменяет фото только после успешного создания нового комплекта"""

    if not images:
        raise ImageDownloadError('Нет подготовленных изображений')

    new_picture_ids: list[int] = []
    for position, image in enumerate(images, start=1):
        picture = Picture(product=product, source=AUTOTRADE_SOURCE, sort_order=position)
        picture.image.save(image.filename, ContentFile(image.content), save=False)
        picture.save()
        new_picture_ids.append(picture.id)

    Product.objects.select_for_update().get(id=product.id)
    Picture.objects.filter(product=product, source=AUTOTRADE_SOURCE).exclude(id__in=new_picture_ids).delete()

    return len(new_picture_ids)
