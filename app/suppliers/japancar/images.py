from io import BytesIO
from hashlib import sha256
from dataclasses import dataclass
from urllib.parse import urlparse

from django.db import transaction
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile

from PIL import Image

from catalog.models import Picture, Product

from .models import JCPicture, JCProduct


JAPANCAR_SOURCE = 'japancar'


class ImageDownloadError(RuntimeError):
    """Не удалось подготовить полный комплект изображений товара"""


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    url: str
    filename: str
    content: bytes


def _filename_from_url(url: str, position: int) -> str:
    path: str = urlparse(url).path
    suffix: str = ''
    if '.' in path:
        suffix = path.rsplit('.', maxsplit=1)[-1].lower()

    if suffix not in {'jpg', 'jpeg', 'png', 'webp', 'avif', 'heic', 'heif'}:
        suffix = 'jpg'

    return f'japancar-{position}.{suffix}'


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
        try:
            content: bytes = http_client.request_bytes(url)
        except Exception as exc:
            raise ImageDownloadError(f'Не удалось скачать изображение: {url}') from exc

        _validate_image(content=content, url=url)
        images.append(
            DownloadedImage(
                url=url,
                filename=_filename_from_url(url=url, position=position),
                content=content,
            ),
        )

    return images


@transaction.atomic
def replace_export_images(*, product: JCProduct, images: list[DownloadedImage]) -> None:
    JCProduct.objects.select_for_update().get(pk=product.pk)
    existing = list(product.pictures.all())
    checksums = [sha256(image.content).hexdigest() for image in images]
    if [picture.checksum for picture in existing] == checksums:
        return

    try:
        for position, (image, checksum) in enumerate(zip(images, checksums, strict=True), start=1):
            JCPicture.objects.create(
                product=product,
                sort_order=position,
                checksum=checksum,
                image=ContentFile(image.content, name=image.filename),
            )
    except (ValidationError, OSError) as exc:
        raise ImageDownloadError('Не удалось сохранить фотографии JapanCar') from exc

    product.pictures.filter(pk__in=[picture.pk for picture in existing]).delete()


@transaction.atomic
def replace_product_pictures(*, product: Product, images: list[DownloadedImage]) -> int:
    """Заменяет фото только после успешного создания нового комплекта"""

    if not images:
        raise ImageDownloadError('Нет подготовленных изображений')

    new_picture_ids: list[int] = []
    for position, image in enumerate(images, start=1):
        picture = Picture(product=product, source=JAPANCAR_SOURCE, sort_order=position)
        picture.image.save(image.filename, ContentFile(image.content), save=False)
        picture.save()
        new_picture_ids.append(picture.id)

    Product.objects.select_for_update().get(id=product.id)
    Picture.objects.filter(product=product, source=JAPANCAR_SOURCE).exclude(id__in=new_picture_ids).delete()

    return len(new_picture_ids)
