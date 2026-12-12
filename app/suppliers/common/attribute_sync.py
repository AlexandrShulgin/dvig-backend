"""Общий движок синхронизации характеристик поставщика в catalog.ProductAttributeValue.

Supplier-агностичные примитивы: разбор значения по типу атрибута, проверка доступности
атрибута для категории и батчевый upsert значений. Конкретный поставщик собирает
`desired` (attr_id → (Attribute, defaults)) из своих моделей и зовёт
`sync_product_attribute_values`.
"""

import logging

from re import compile as re_compile
from decimal import Decimal, InvalidOperation
from datetime import date
from collections import defaultdict

from catalog.models import DataTypeChoices, CategoryAttribute, ProductAttributeValue
from utils.conversions import apply_conversion_function


logger = logging.getLogger(__name__)

_NUMBER_RE = re_compile(r'[-+]?\d+(?:[,.]\d+)?')
_TRUE_VALUES = frozenset({'1', 'true', 'yes', 'y', 'да', 'истина'})
_FALSE_VALUES = frozenset({'0', 'false', 'no', 'n', 'нет', 'ложь'})

VALUE_FIELDS = (
    'value_choice',
    'value_string',
    'value_integer',
    'value_float',
    'value_boolean',
    'value_date',
)


def empty_value_defaults() -> dict:
    return dict.fromkeys(VALUE_FIELDS)


def parse_decimal_value(raw_value) -> Decimal | None:
    """Извлекает первое числовое значение из строки"""

    match = _NUMBER_RE.search(str(raw_value or ''))
    if not match:
        return None

    try:
        return Decimal(match.group(0).replace(',', '.'))
    except InvalidOperation:
        return None


def parse_boolean_value(raw_value) -> bool | None:
    normalized_value = str(raw_value or '').strip().casefold()
    if normalized_value in _TRUE_VALUES:
        return True
    if normalized_value in _FALSE_VALUES:
        return False
    return None


def build_attribute_value_defaults(*, attribute, raw_value, conversion_function: str = '') -> dict | None:
    """Формирует defaults для ProductAttributeValue из сырого значения по типу атрибута"""

    defaults = empty_value_defaults()

    if attribute.data_type == DataTypeChoices.STRING:
        defaults['value_string'] = str(raw_value)[:128]
        return defaults

    if attribute.data_type in (DataTypeChoices.INTEGER, DataTypeChoices.FLOAT):
        decimal_value = parse_decimal_value(raw_value)
        if decimal_value is None:
            return None

        if conversion_function:
            decimal_value = apply_conversion_function(conversion_function, decimal_value)

        if attribute.data_type == DataTypeChoices.INTEGER:
            defaults['value_integer'] = int(decimal_value)
        else:
            defaults['value_float'] = float(decimal_value)
        return defaults

    if attribute.data_type == DataTypeChoices.BOOLEAN:
        boolean_value = parse_boolean_value(raw_value)
        if boolean_value is None:
            return None

        defaults['value_boolean'] = boolean_value
        return defaults

    if attribute.data_type == DataTypeChoices.DATE:
        try:
            defaults['value_date'] = date.fromisoformat(str(raw_value).strip())
        except ValueError:
            return None
        return defaults

    return None


def build_enum_attribute_value_defaults(attribute_choice) -> dict:
    defaults = empty_value_defaults()
    defaults['value_choice'] = attribute_choice
    return defaults


def get_available_attribute_ids(product) -> set[int]:
    """Атрибуты, явно доступные категории товара"""

    if not product.category_id:
        return set()

    return set(CategoryAttribute.objects.filter(category_id=product.category_id).values_list('attribute_id', flat=True))


def is_attribute_available(*, attribute, category_attribute_ids: set[int]) -> bool:
    return bool(attribute.is_global or attribute.id in category_attribute_ids)


def build_mapped_property_defaults(
    *,
    attribute,
    raw_value,
    conversion_function: str = '',
    mapped_choice=None,
    log_ref: str = '',
) -> dict | None:
    """defaults для одного свойства: enum — по mapped_choice, иначе по типу значения. None = пропустить."""

    try:
        if attribute.data_type == DataTypeChoices.ENUM:
            if not mapped_choice:
                logger.info('Нет маппинга значения "%s" для атрибута %s (%s)', raw_value, attribute.id, log_ref)
                return None
            if mapped_choice.attribute_id != attribute.id:
                logger.info('Маппинг значения %s связан с вариантом чужого атрибута, пропущено', log_ref)
                return None
            return build_enum_attribute_value_defaults(mapped_choice)

        defaults = build_attribute_value_defaults(
            attribute=attribute, raw_value=raw_value, conversion_function=conversion_function
        )
        if defaults is None:
            logger.info('Не удалось преобразовать значение "%s" для атрибута %s', raw_value, attribute.id)
        return defaults
    except ValueError:
        logger.warning('Не удалось применить конвертацию "%s" (%s)', conversion_function, log_ref, exc_info=True)
        return None


def sync_product_attribute_values(product, desired: dict) -> int:
    """Батч-применяет desired {attr_id: (Attribute, defaults)} к ProductAttributeValue.

    Возвращает число созданных/изменённых записей. Старые значения других атрибутов не трогает.
    """
    if not desired:
        return 0

    existing_avs: dict[int, ProductAttributeValue] = {
        av.attribute_id: av
        for av in ProductAttributeValue.objects.filter(
            product=product,
            attribute_id__in=desired.keys(),
        ).select_related('value_choice')
    }

    to_create: list[ProductAttributeValue] = []
    to_update_groups: dict[tuple, list[ProductAttributeValue]] = defaultdict(list)
    updated_count = 0

    for attr_id, (_attribute, defaults) in desired.items():
        if attr_id in existing_avs:
            av = existing_avs[attr_id]
            changed: list[str] = []
            for field_name in VALUE_FIELDS:
                new_val = defaults.get(field_name)
                if field_name == 'value_choice':
                    new_val_id = new_val.id if new_val else None
                    if av.value_choice_id == new_val_id:
                        continue
                    av.value_choice = new_val
                elif getattr(av, field_name) == new_val:
                    continue
                else:
                    setattr(av, field_name, new_val)
                changed.append(field_name)
            if changed:
                to_update_groups[tuple(sorted(changed))].append(av)
                updated_count += 1
        else:
            to_create.append(ProductAttributeValue(product=product, attribute_id=attr_id, **defaults))
            updated_count += 1

    if to_create:
        ProductAttributeValue.objects.bulk_create(to_create, ignore_conflicts=True)

    for fields_tuple, avs in to_update_groups.items():
        ProductAttributeValue.objects.bulk_update(avs, fields=list(fields_tuple))

    return updated_count
