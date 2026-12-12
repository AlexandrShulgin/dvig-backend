from io import BytesIO
from decimal import Decimal
from pathlib import Path, PurePosixPath

from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import MaxValueValidator, MinValueValidator, FileExtensionValidator

from PIL import Image, ImageOps, UnidentifiedImageError
from uuid_utils import uuid7
from pillow_heif import read_heif

from .validators import (
    INNValidator,
    KPPValidator,
    normalize_kpp,
    OGRNValidator,
    OGRNIPValidator,
    normalize_digits,
    OGRNOrOGRNIPValidator,
)


def get_image_extension_validator():
    return FileExtensionValidator(
        allowed_extensions=getattr(
            settings, 'ALLOWED_UPLOAD_EXTENSIONS', ['jpg', 'jpeg', 'png', 'webp', 'avif', 'heic', 'heif']
        )
    )


def get_file_extension_validator():
    return FileExtensionValidator(
        allowed_extensions=getattr(
            settings,
            'ALLOWED_UPLOAD_FILE_EXTENSIONS',
            ['jpg', 'jpeg', 'png', 'webp', 'gif', 'pdf', 'doc', 'docx', 'xls', 'xlsx', 'zip', 'rar', 'txt', 'csv'],
        )
    )


def get_max_upload_image_bytes() -> int:
    return getattr(settings, 'MAX_UPLOAD_IMAGE_BYTES', 10 * 1024 * 1024)


def get_max_upload_image_pixels() -> int:
    return getattr(settings, 'MAX_UPLOAD_IMAGE_PIXELS', 40_000_000)


def append_unique_validator(validators: list, validator) -> list:
    """
    Добавляет валидатор только если эквивалентного ещё нет.

    Это важно для стабильного migration-state:
    при реконструкции поля из миграции Django передаёт validators в kwargs,
    и без дедупликации валидаторы начинают накапливаться.
    """

    unique_validators = []

    for current_validator in [*validators, validator]:
        if current_validator in unique_validators:
            continue
        unique_validators.append(current_validator)

    validators[:] = unique_validators

    return validators


class MoneyField(models.DecimalField):
    """Цена в рублях с копейками"""

    description = 'Цена в рублях'

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_digits', 10)
        kwargs.setdefault('decimal_places', 2)
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, MinValueValidator(Decimal(0)))
        append_unique_validator(validators, MaxValueValidator(Decimal('99999999.99')))
        super().__init__(*args, validators=validators, **kwargs)

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()

        if kwargs.get('max_digits') == 10:
            kwargs.pop('max_digits')
        if kwargs.get('decimal_places') == 2:
            kwargs.pop('decimal_places')

        return name, path, args, kwargs


class SmartImageField(models.ImageField):
    """
    ImageField с:
    - валидацией размера и расширения
    - конвертацией любых поддерживаемых форматов в WEBP
    - генерацией имени файла через uuid7
    - поддержкой стандартного upload_to, но filename всегда поменяется на uuid7.webp
    """

    def __init__(self, *args, **kwargs):
        self._original_upload_to = kwargs.pop('upload_to', '')
        kwargs.setdefault('validators', [get_image_extension_validator()])
        kwargs['upload_to'] = self.generate_upload_path
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        name, field_path, args, kwargs = super().deconstruct()
        kwargs['upload_to'] = self._original_upload_to
        return name, field_path, args, kwargs

    def _resolve_dirname(self, instance, filename):
        upload_to = self._original_upload_to

        if not upload_to:
            return self._default_dirname(instance)

        if callable(upload_to):
            resolved = upload_to(instance, filename)
            # callable может вернуть и полный путь с filename, и только директорию
            if resolved.endswith(('/', '\\')):
                return resolved.rstrip('/\\').replace('\\', '/')
            dirname = PurePosixPath(resolved.replace('\\', '/')).parent.as_posix()
            return dirname if dirname != '.' else self._default_dirname(instance)

        dirname = str(upload_to).rstrip('/\\')
        return dirname or self._default_dirname(instance)

    def _default_dirname(self, instance) -> str:
        """Формирование пути для сохранения файла"""

        return f'{instance._meta.app_label}/{instance._meta.model_name}/{self.name}'

    def _open_image(self, file_obj, ext: str) -> Image.Image:
        file_obj.seek(0)
        image_file = BytesIO(file_obj.read())
        image_file.seek(0)

        if ext in ['.heic', '.heif']:
            heif_file = read_heif(image_file.read())
            return Image.frombytes(mode=heif_file.mode, size=heif_file.size, data=heif_file.data, decoder_name='raw')

        return Image.open(image_file)

    @staticmethod
    def _get_upload_size(file_obj) -> int | None:
        file_size = getattr(file_obj, 'size', None)
        if file_size is not None:
            return file_size

        try:
            current_position = file_obj.tell()
            file_obj.seek(0, 2)
            file_size = file_obj.tell()
            file_obj.seek(current_position)
        except AttributeError, OSError:
            return None

        return file_size

    def _validate_upload(self, file_obj) -> None:
        for validator in self.validators:
            validator(file_obj)

        file_size = self._get_upload_size(file_obj)
        max_file_size = get_max_upload_image_bytes()
        if file_size is not None and max_file_size and file_size > max_file_size:
            raise ValidationError(f'Размер изображения не должен превышать {max_file_size} байт')

        ext = Path(file_obj.name).suffix.lower()
        try:
            image = self._open_image(file_obj, ext)
        except (OSError, UnidentifiedImageError, ValueError) as exc:
            raise ValidationError('Файл не является поддерживаемым изображением') from exc

        try:
            width, height = image.size
            max_pixels = get_max_upload_image_pixels()
            if max_pixels and width * height > max_pixels:
                raise ValidationError(f'Разрешение изображения не должно превышать {max_pixels} пикселей')
        finally:
            image.close()
            file_obj.seek(0)

    def _convert_to_webp_content(self, file_obj, ext: str) -> ContentFile:
        """Конвертация изображения в WebP"""

        image = self._open_image(file_obj, ext)
        image = ImageOps.exif_transpose(image)

        try:
            has_alpha = 'A' in image.getbands() or 'transparency' in image.info
            target_mode = 'RGBA' if has_alpha else 'RGB'
            if image.mode != target_mode:
                image = image.convert(target_mode)

            buffer = BytesIO()
            image.save(buffer, format='WEBP', quality=80, method=6, optimize=True, lossless=False)
            buffer.seek(0)
            return ContentFile(buffer.read())
        finally:
            image.close()

    def generate_upload_path(self, instance, filename):
        dirname = self._resolve_dirname(instance, filename)
        new_filename: str = f'{uuid7()}.webp'
        return (PurePosixPath(dirname.replace('\\', '/')) / new_filename).as_posix() if dirname else new_filename

    def pre_save(self, model_instance, add):
        file = getattr(model_instance, self.attname)
        if file and not file._committed:
            self._validate_upload(file)
            ext = Path(file.name).suffix.lower()  # TODO: Проверить вот этот момент на 123.png.jpeg
            new_name = self.generate_upload_path(model_instance, file.name)
            file.save(new_name, self._convert_to_webp_content(file.file, ext), save=False)

        return super().pre_save(model_instance, add)


class SmartFileField(models.FileField):
    """FileField с валидацией расширения и генерацией имени файла через uuid7"""

    def __init__(self, *args, **kwargs):
        self._original_upload_to = kwargs.pop('upload_to', '')
        kwargs.setdefault('validators', [get_file_extension_validator()])
        kwargs['upload_to'] = self.generate_upload_path
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        name, field_path, args, kwargs = super().deconstruct()
        kwargs['upload_to'] = self._original_upload_to
        return name, field_path, args, kwargs

    def _resolve_dirname(self, instance, filename):
        upload_to = self._original_upload_to

        if not upload_to:
            return f'{instance._meta.app_label}/{instance._meta.model_name}/{self.name}'

        if callable(upload_to):
            resolved = upload_to(instance, filename)
            if resolved.endswith(('/', '\\')):
                return resolved.rstrip('/\\').replace('\\', '/')
            dirname = PurePosixPath(resolved.replace('\\', '/')).parent.as_posix()
            return dirname if dirname != '.' else f'{instance._meta.app_label}/{instance._meta.model_name}/{self.name}'

        return str(upload_to).rstrip('/\\') or f'{instance._meta.app_label}/{instance._meta.model_name}/{self.name}'

    def generate_upload_path(self, instance, filename):
        suffix = PurePosixPath(filename).suffix.lower()
        dirname = self._resolve_dirname(instance, filename)
        new_filename = f'{uuid7()}{suffix}'
        return (PurePosixPath(dirname.replace('\\', '/')) / new_filename).as_posix() if dirname else new_filename


class SmartForeignKey(models.ForeignKey):
    """Умный ForeignKey который подтягивает verbose_name из _meta связанной модели, если он не указан"""

    def set_attributes_from_rel(self):
        super().set_attributes_from_rel()
        if self._verbose_name is None:
            self.verbose_name = self.remote_field.model._meta.verbose_name

    """
    def contribute_to_class(self, cls, name, private_only=False, **kwargs):
        # Если related_name явно не задан и нет model-level default_related_name,
        # выставляем безопасный уникальный reverse name.
        if self.remote_field.related_name is None and cls._meta.default_related_name is None:
            self.remote_field.related_name = f"{cls._meta.app_label}_{cls._meta.model_name}_{name}"
        super().contribute_to_class(cls, name, private_only=private_only, **kwargs)
    """


class INNField(models.CharField):
    description = 'ИНН'

    def __init__(self, *args, allowed_lengths=(10, 12), **kwargs):
        kwargs.setdefault('max_length', max(allowed_lengths))
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, INNValidator(allowed_lengths=allowed_lengths))

        self.allowed_lengths = allowed_lengths

        super().__init__(*args, validators=validators, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()

        if self.allowed_lengths != (10, 12):
            kwargs['allowed_lengths'] = self.allowed_lengths

        return name, path, args, kwargs


class OrganizationINNField(INNField):
    description = 'ИНН организации'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, allowed_lengths=(10,), **kwargs)


class PersonINNField(INNField):
    description = 'ИНН физлица / ИП'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, allowed_lengths=(12,), **kwargs)


class KPPField(models.CharField):
    description = 'КПП'

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_length', 9)
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, KPPValidator())

        super().__init__(*args, validators=validators, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)

        if value in self.empty_values:
            return value

        return normalize_kpp(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)

        if value in self.empty_values:
            return value

        return normalize_kpp(value)


class OGRNField(models.CharField):
    description = 'ОГРН'

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_length', 13)
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, OGRNValidator())

        super().__init__(*args, validators=validators, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)


class OGRNIPField(models.CharField):
    description = 'ОГРНИП'

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_length', 15)
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, OGRNIPValidator())

        super().__init__(*args, validators=validators, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)


class OGRNOrOGRNIPField(models.CharField):
    description = 'ОГРН или ОГРНИП'

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_length', 15)
        validators = list(kwargs.pop('validators', []))
        append_unique_validator(validators, OGRNOrOGRNIPValidator())

        super().__init__(*args, validators=validators, **kwargs)

    def to_python(self, value):
        value = super().to_python(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)

        if value in self.empty_values:
            return value

        return normalize_digits(value)


class AddressField(models.CharField):
    """Поле адреса с DaData-подсказками в админке

    При выборе подсказки координаты автоматически заполнят связанный PointField,
    если передан параметр geo_field (имя поля PointField на модели).
    """

    description = 'Адрес'

    def __init__(
        self, *args, verbose_name: str = 'Адрес', max_length: int = 255, geo_field: str | None = None, **kwargs
    ):
        super().__init__(*args, verbose_name=verbose_name, max_length=max_length, **kwargs)
        self.geo_field = geo_field

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        if self.geo_field is not None:
            kwargs['geo_field'] = self.geo_field
        return name, path, args, kwargs

    def formfield(self, **kwargs):
        from common.widgets import AddressWidget

        widget_kwargs = {}
        if self.geo_field is not None:
            widget_kwargs['geo_field'] = self.geo_field
        kwargs['widget'] = AddressWidget(**widget_kwargs)
        return super().formfield(**kwargs)
