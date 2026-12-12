from dataclasses import dataclass

from django.db import models
from django.apps import apps
from django.conf import settings
from django.core.checks import (
    Tags,
    Error,
    Warning as CheckWarning,
    register,
)

from common.fields import SmartForeignKey, SmartImageField
from common.constraints import SmartUniqueConstraint


@dataclass(frozen=True, slots=True)
class FieldReplacementRule:
    msg: str
    hint: str
    warning_id: str
    base_field_type: type[models.Field]
    expected_field_type: type[models.Field]


FIELD_REPLACEMENT_RULE_IGNORE: list[str] = [
    'core.HistoricalUser.history_user',
    'japancar.JCProductData.product',  # Возможно стоит доработать проверку
    'cdek.CDEKCountry.country',
    'cdek.CDEKRegion.region',
    'cdek.CDEKCity.city',
    'catalog.CatalogPartTypePrediction.product',  # OneToOneField не заменяется SmartForeignKey
]


IMAGE_FIELD_RULE = FieldReplacementRule(
    msg='Используется ImageField вместо SmartImageField',
    hint='Замените models.ImageField на common.fields.SmartImageField',
    warning_id='dvig.W001',
    base_field_type=models.ImageField,
    expected_field_type=SmartImageField,
)


FOREIGN_KEY_RULE = FieldReplacementRule(
    msg='Используется ForeignKey вместо SmartForeignKey',
    hint='Замените models.ForeignKey на common.fields.SmartForeignKey',
    warning_id='dvig.W002',
    base_field_type=models.ForeignKey,
    expected_field_type=SmartForeignKey,
)


def _iter_own_app_configs(app_configs=None):
    """Возвращает конфиги приложений, считающихся "своими" по OWN_APPS/INSTALLED_APPS"""

    configured_own_apps = set(getattr(settings, 'OWN_APPS', getattr(settings, 'INSTALLED_APPS', [])))
    if not configured_own_apps:
        return

    target_configs = app_configs if app_configs is not None else apps.get_app_configs()
    for app_config in target_configs:
        app_config_path = f'{app_config.__class__.__module__}.{app_config.__class__.__name__}'
        if app_config_path in configured_own_apps or app_config.name in configured_own_apps:
            yield app_config


def _iter_supplier_app_configs(app_configs=None):
    """Возвращает конфиги приложений поставщиков (suppliers.*)."""

    target_configs = app_configs if app_configs is not None else apps.get_app_configs()
    for app_config in target_configs:
        if app_config.name.startswith('suppliers.') and app_config.name != 'suppliers.common':
            yield app_config


def _build_field_replacement_warnings(rule: FieldReplacementRule, app_configs=None) -> list[CheckWarning]:
    """Формирует предупреждения для полей, которые должны быть заменены на кастомный тип"""

    warnings: list[CheckWarning] = []

    for app_config in _iter_own_app_configs(app_configs):
        for model in app_config.get_models():
            for field in model._meta.local_fields:
                if not isinstance(field, rule.base_field_type) or isinstance(field, rule.expected_field_type):
                    continue

                if str(field) in FIELD_REPLACEMENT_RULE_IGNORE:  # Игнорируем эти модели
                    continue

                warnings.append(CheckWarning(msg=rule.msg, hint=rule.hint, obj=field, id=rule.warning_id))

    return warnings


def _build_unique_constraint_warnings(app_configs=None) -> list[CheckWarning]:
    """Формирует предупреждения для моделей с обычным UniqueConstraint вместо SmartUniqueConstraint"""

    warnings: list[CheckWarning] = []

    for app_config in _iter_own_app_configs(app_configs):
        for model in app_config.get_models():
            for constraint in model._meta.constraints:
                if not isinstance(constraint, models.UniqueConstraint) or isinstance(constraint, SmartUniqueConstraint):
                    continue

                warnings.append(
                    CheckWarning(
                        msg='Используется UniqueConstraint вместо SmartUniqueConstraint',
                        hint='Замените models.UniqueConstraint на common.constraints.SmartUniqueConstraint',
                        obj=model,
                        id='dvig.W003',
                    )
                )

    return warnings


def _build_supplier_prefix_errors(app_configs=None) -> list[Error]:
    """Проверяет наличие валидного prefix в AppConfig каждого supplier-приложения."""

    errors: list[Error] = []
    for app_config in _iter_supplier_app_configs(app_configs):
        prefix = getattr(app_config, 'prefix', None)
        if isinstance(prefix, str):
            prefix = prefix.strip()

        if prefix:
            continue

        errors.append(
            Error(
                msg='В приложении поставщика отсутствует prefix в AppConfig',
                hint=f'Добавьте атрибут prefix в {app_config.__class__.__name__}',
                obj=app_config,
                id='dvig.E001',
            )
        )

    return errors


def _build_supplier_model_prefix_errors(app_configs=None) -> list[Error]:
    """Проверяет, что имена моделей supplier-приложения начинаются с его prefix."""

    errors: list[Error] = []
    for app_config in _iter_supplier_app_configs(app_configs):
        prefix = getattr(app_config, 'prefix', None)
        if not isinstance(prefix, str):
            continue

        prefix = prefix.strip()
        if not prefix:
            continue

        for model in app_config.get_models():
            if model.__name__.startswith(prefix):
                continue

            errors.append(
                Error(
                    msg='Имя модели поставщика не начинается с префикса приложения',
                    hint=f'Переименуйте модель так, чтобы она начиналась с "{prefix}"',
                    obj=model,
                    id='dvig.E002',
                )
            )

    return errors


def _build_yandex_maps_settings_errors() -> list[Error]:
    """Проверяет, что для включённых Яндекс Карт задан API-ключ"""

    if not getattr(settings, 'YANDEX_MAPS_USE', False):
        return []

    if str(getattr(settings, 'YANDEX_MAPS_API_KEY', '') or '').strip():
        return []

    return [
        Error(
            msg='Яндекс Карты включены, но YANDEX_MAPS_API_KEY не задан',
            hint='Укажите YANDEX_MAPS_API_KEY или отключите YANDEX_MAPS_USE',
            id='dvig.E003',
        )
    ]


@register()
def check_yandex_maps_settings(app_configs=None, **kwargs):
    """Проверяет настройки Яндекс Карт"""
    return _build_yandex_maps_settings_errors()


@register(Tags.models)
def check_own_apps_use_smart_image_field(app_configs=None, **kwargs):
    """Проверяет, что в моделях собственных приложений используется SmartImageField вместо ImageField"""
    return _build_field_replacement_warnings(IMAGE_FIELD_RULE, app_configs=app_configs)


@register(Tags.models)
def check_own_apps_use_smart_foreign_key(app_configs=None, **kwargs):
    """Проверяет, что в моделях собственных приложений используется SmartForeignKey вместо ForeignKey"""
    return _build_field_replacement_warnings(FOREIGN_KEY_RULE, app_configs=app_configs)


@register(Tags.models)
def check_own_apps_use_smart_unique_constraint(app_configs=None, **kwargs):
    """Проверяет, что в моделях собственных приложений используется SmartUniqueConstraint вместо UniqueConstraint"""
    return _build_unique_constraint_warnings(app_configs=app_configs)


@register(Tags.models)
def check_supplier_apps_define_prefix(app_configs=None, **kwargs):
    """Проверяет, что каждое suppliers.* приложение имеет валидный prefix в AppConfig."""
    return _build_supplier_prefix_errors(app_configs=app_configs)


@register(Tags.models)
def check_supplier_models_respect_prefix(app_configs=None, **kwargs):
    """Проверяет, что все модели suppliers.* приложения начинаются с префикса app prefix."""
    return _build_supplier_model_prefix_errors(app_configs=app_configs)
