from typing import Any, ClassVar

from dataclasses import dataclass

from django.db.models import Model
from django.core.exceptions import ValidationError, ImproperlyConfigured

from utils.registry import Registry


@dataclass(frozen=True, slots=True)
class MailImportETLConfig:
    slug: str
    parameters: dict[str, Any]
    wrapper_kwargs: dict[str, Any]


class MailImportProcessor:
    """Базовый обработчик почтового вложения поставщика"""

    slug: ClassVar[str]
    warehouse_model: ClassVar[type[Model] | None] = None
    warehouse_refresh_etl: ClassVar[str | None] = None

    @classmethod
    def warehouse_choices(cls) -> list[tuple[str, str]]:
        if cls.warehouse_model is None:
            return []
        choices = []
        for warehouse in cls.warehouse_model.objects.filter(is_active=True).order_by('name', 'pk'):
            parts = [warehouse.name, getattr(warehouse, 'code', ''), getattr(warehouse, 'city', '')]
            label = ' · '.join(str(part) for part in parts if part)
            choices.append((str(warehouse.pk), label))
        return choices

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> None:
        """Проверяет общий формат конфигурации до запуска задачи, чтобы ошибка была видна ещё в admin"""

        if not isinstance(config, dict):
            raise ValidationError('Конфигурация обработчика должна быть JSON-объектом')

    @classmethod
    def build_etl_config(cls, *, config: dict[str, Any], file_storage_name: str) -> MailImportETLConfig:
        """Строит безопасные параметры ETL, чтобы общий почтовый pipeline не зависел от поставщика"""

        raise NotImplementedError


_processor_registry: Registry[MailImportProcessor] = Registry(
    base_cls=MailImportProcessor,
    config_error=ImproperlyConfigured,
    module_suffix='mail_import',
    slug_label='обработчика почтового импорта',
)


def register_mail_import_processor(processor_cls: type[MailImportProcessor] | None = None, *, slug: str | None = None):
    """Регистрирует обработчик по стабильному slug, чтобы маршруты из БД не зависели от импортов классов"""

    return _processor_registry.register(processor_cls, slug=slug)


def get_mail_import_processor(slug: str) -> type[MailImportProcessor]:
    """Возвращает разрешённый обработчик, чтобы маршрут не мог запускать произвольный код"""

    return _processor_registry.get(slug)


def get_mail_import_processors() -> dict[str, type[MailImportProcessor]]:
    """Возвращает обработчики для формы admin и централизованной проверки конфигурации"""

    return _processor_registry.get_all()
