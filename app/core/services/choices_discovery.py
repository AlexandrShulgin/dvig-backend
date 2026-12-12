from collections import OrderedDict
from collections.abc import Iterable

from django.db import models
from django.apps import apps
from django.utils.encoding import force_str


PUBLIC_CHOICES: set[str] = {
    'core.user.gender',
    'core.order.status',
    'core.order.delivery_method',
    'core.orderitem.status',
    'catalog.productstock.stock_mode',
    'vehicle.engine.fuel',
    'vehicle.modification.drive',
    'vehicle.modification.transmission',
}


def flatten_choices(choices: Iterable) -> OrderedDict[str, str]:
    """
    Превращает Django choices в плоский dict

    Поддерживает:
    - models.TextChoices
    - обычные tuple/list choices
    - grouped choices
    """

    result = OrderedDict()

    if callable(choices):
        choices = choices()

    for value, label in choices:
        # grouped choices:
        # (
        #   ('engine', (('gasoline', 'Бензин'), ('diesel', 'Дизель'))),
        # )
        if isinstance(label, (list, tuple)):
            for nested_value, nested_label in label:
                result[str(nested_value)] = force_str(nested_label)
        else:
            result[str(value)] = force_str(label)

    return result


def get_project_choices(
    *,
    include_apps: list[str] | None = None,
    exclude_apps: list[str] | None = None,
    skip_empty_value: bool = True,
) -> dict[str, dict[str, str]]:
    """
    Автоматически собирает choices по всем моделям проекта

    Ключ формата:
    app_label.model_name.field_name
    """

    include_apps: list = list(set(include_apps or []))
    exclude_apps: list = list(set(exclude_apps or []))

    result: dict = OrderedDict()

    for model in apps.get_models():
        app_label = model._meta.app_label

        if include_apps and app_label not in include_apps:
            continue

        if app_label in exclude_apps:
            continue

        for field in model._meta.get_fields():
            if not isinstance(field, models.Field):
                continue

            if not getattr(field, 'choices', None):
                continue

            choices = flatten_choices(field.choices)

            if skip_empty_value:
                choices = OrderedDict((key, value) for key, value in choices.items() if key not in ('', 'None', 'null'))

            if not choices:
                continue

            key: str = f'{app_label}.{model._meta.model_name}.{field.name}'

            if key in PUBLIC_CHOICES:
                result[key] = choices

    return result


def as_list(values: dict[str, str]) -> list[dict[str, str]]:
    return [{'key': key, 'value': value} for key, value in values.items()]
