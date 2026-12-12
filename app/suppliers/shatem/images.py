from urllib.parse import urlsplit

from django.db import transaction
from django.core.files.base import ContentFile

from httpx import Client, TransportError

from common.fields import get_max_upload_image_bytes
from catalog.models import Picture, Product, normalize_product_sku


SHATEM_IMAGES_BASE_URL = 'https://cdn.shate-m.ru/pictures'


def copy_catalog_pictures(source, *, client):
    """Добавляет недостающие фото с CDN, сохраняя существующие изображения и ручное выключение"""
    from .models import SMProduct

    if (
        not source.product_id
        or source.product.seller_id != 1
        or source.product.brand_id != source.brand.brand_id
        or source.product.sku_normalized != normalize_product_sku(source.article)
        or Picture.objects.filter(product_id=source.product_id).exists()
    ):
        return 0
    downloaded = []
    for url in dict.fromkeys(source.image_urls or []):
        parsed = urlsplit(url)
        if (
            parsed.scheme != 'https'
            or parsed.netloc != 'cdn.shate-m.ru'
            or not parsed.path.startswith('/pictures/')
            or not parsed.path.endswith('.jpg')
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError('Неожиданный адрес фотографии Шате-М')
        with client.stream('GET', url, follow_redirects=False) as response:
            response.raise_for_status()
            content = bytearray()
            limit = get_max_upload_image_bytes() or 10 * 1024 * 1024
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > limit:
                    raise ValueError('Слишком большое изображение Шате-М')
            downloaded.append(ContentFile(bytes(content), name='shatem.jpg'))
    saved = []
    try:
        with transaction.atomic():
            locked = SMProduct.objects.select_for_update().get(pk=source.pk)
            Product.objects.select_for_update().get(pk=source.product_id)
            if locked.product_id != source.product_id or Picture.objects.filter(product_id=source.product_id).exists():
                return 0
            for position, content in enumerate(downloaded, start=1):
                picture = Picture(product_id=source.product_id, source='shatem', sort_order=position, image=content)
                picture.save()
                saved.append(picture.image)
    except Exception:
        for image in saved:
            image.storage.delete(image.name)
        raise
    return len(saved)


def get_shatem_images(article_id: int, max_images: int = 20, *, client: Client | None = None) -> list[str]:
    """Возвращает существующие изображения артикула до первого пропуска"""

    if article_id <= 0:
        raise ValueError('article_id должен быть положительным')
    if max_images < 0:
        raise ValueError('max_images не может быть отрицательным')

    http = client or Client(timeout=10, follow_redirects=True)
    try:
        result = []
        directory = article_id // 10000
        for number in range(1, max_images + 1):
            url = f'{SHATEM_IMAGES_BASE_URL}/{directory}/{article_id}_{number}.jpg'
            for attempt in range(3):
                try:
                    response = http.head(url)
                    break
                except TransportError:
                    if attempt == 2:
                        raise
            if response.status_code == 404:
                break
            response.raise_for_status()
            result.append(url)
        return result
    finally:
        if client is None:
            http.close()
