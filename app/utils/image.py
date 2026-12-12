from io import BytesIO
from math import sqrt

from django.core.files.base import ContentFile

from PIL import Image


def make_thumbnail(image_field, size=(250, 200), quality=75, image_format='WEBP') -> ContentFile:
    img = Image.open(image_field)
    img = img.convert('RGB')

    img.thumbnail(size, Image.LANCZOS)

    buffer = BytesIO()
    img.save(buffer, format=image_format, quality=quality, optimize=True)

    return ContentFile(buffer.getvalue())


def compress_to_target_size(
    image_field,
    target_kb: int = 50,
    max_quality: int = 75,
    min_quality: int = 60,
    min_width: int = 600,
    min_height: int = 400,
    image_format: str = 'WEBP',
) -> ContentFile | None:
    """
    Сжимает изображение до target_kb, динамически рассчитывая scale_step
    и никогда не уменьшая ниже min_width x min_height
    """

    img = Image.open(image_field)
    img = img.convert('RGB')

    quality = max_quality

    while True:
        buffer = BytesIO()
        img.save(
            buffer,
            format=image_format,
            quality=quality,
            optimize=True,
            method=6,
        )

        current_kb = buffer.tell() / 1024

        # уложились в вес
        if current_kb <= target_kb:
            return ContentFile(buffer.getvalue())

        # достигли минимальных размеров → жмём только качество
        if img.width <= min_width or img.height <= min_height:
            if quality > min_quality:
                quality -= 5
                continue

            return ContentFile(buffer.getvalue())

        # динамический scale_step
        scale = sqrt(target_kb / current_kb)

        # ограничиваем шаг, чтобы не было скачков
        scale = max(0.7, min(scale, 0.95))

        new_width = max(int(img.width * scale), min_width)
        new_height = max(int(img.height * scale), min_height)

        # если дальше уменьшать нельзя → только качество
        if new_width == img.width and new_height == img.height:
            if quality > min_quality:
                quality -= 5
                continue

            # ниже качества и размеров уже нельзя
            return ContentFile(buffer.getvalue())

        # уменьшаем изображение
        img = img.resize(size=(new_width, new_height), resample=Image.LANCZOS)
