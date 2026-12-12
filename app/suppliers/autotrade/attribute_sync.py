"""Синхронизация свойств AutoTrade в catalog.ProductAttributeValue.

Общий движок вынесен в suppliers.common.attribute_sync; здесь — сборка `desired`
из AutoTrade-специфики (состояние по умолчанию, страна происхождения, ATProperty).
"""

import logging

from catalog.models import AttributeChoice, DataTypeChoices
from suppliers.common.attribute_sync import (
    is_attribute_available,
    get_available_attribute_ids,
    sync_product_attribute_values,
    build_mapped_property_defaults,
    build_enum_attribute_value_defaults,
)

from .models import ATPart, ATProperty, ATPropertyValueMapping
from .normalizers import normalize_property_source_value


logger = logging.getLogger(__name__)

DEFAULT_CONDITION_ATTRIBUTE_NAME = 'Состояние'
DEFAULT_CONDITION_CHOICE_VALUE = 'Новое'


def get_property_value_mappings(properties: list[ATProperty]) -> dict[tuple[int, str], AttributeChoice]:
    """Загружает маппинги значений AutoTrade для переданного набора свойств"""

    property_key_ids = {property_value.key_id for property_value in properties if property_value.key_id}
    if not property_key_ids:
        return {}

    mappings = (
        ATPropertyValueMapping.objects.filter(property_key_id__in=property_key_ids, is_active=True)
        .select_related('attribute_choice', 'attribute_choice__attribute')
        .order_by('property_key_id', 'source_value_normalized')
    )
    return {
        (mapping.property_key_id, mapping.source_value_normalized): mapping.attribute_choice for mapping in mappings
    }


def get_default_condition_choice() -> AttributeChoice | None:
    """Вариант значения каталога для дефолтного состояния товара AutoTrade"""

    return (
        AttributeChoice.objects.filter(
            attribute__name=DEFAULT_CONDITION_ATTRIBUTE_NAME,
            attribute__data_type=DataTypeChoices.ENUM,
            attribute__is_active=True,
            value=DEFAULT_CONDITION_CHOICE_VALUE,
        )
        .select_related('attribute')
        .first()
    )


def _collect_desired_attributes(
    part: ATPart,
    properties: list[ATProperty],
    condition_choice: AttributeChoice | None,
    category_attribute_ids: set[int],
) -> dict[int, tuple]:
    """Собирает желаемые значения атрибутов: attr_id → (Attribute, defaults)."""

    desired: dict[int, tuple] = {}

    # 1. Состояние по умолчанию
    if condition_choice is None:
        condition_choice = get_default_condition_choice()
    if condition_choice:
        attr = condition_choice.attribute
        if is_attribute_available(attribute=attr, category_attribute_ids=category_attribute_ids):
            desired[attr.id] = (attr, build_enum_attribute_value_defaults(condition_choice))

    # 2. Страна происхождения
    if part.country_of_origin_id and part.country_of_origin.attribute_choice_id:
        attribute_choice = part.country_of_origin.attribute_choice
        attr = attribute_choice.attribute
        if attr.data_type == DataTypeChoices.ENUM and is_attribute_available(
            attribute=attr, category_attribute_ids=category_attribute_ids
        ):
            desired[attr.id] = (attr, build_enum_attribute_value_defaults(attribute_choice))

    # 3. Сопоставленные свойства
    if properties:
        value_mappings = get_property_value_mappings(properties)
        for property_value in properties:
            key = property_value.key
            if not key.attribute_id:
                continue
            attr = key.attribute
            if not is_attribute_available(attribute=attr, category_attribute_ids=category_attribute_ids):
                continue

            mapped_choice = value_mappings.get((key.id, normalize_property_source_value(property_value.value)))
            defaults = build_mapped_property_defaults(
                attribute=attr,
                raw_value=property_value.value,
                conversion_function=key.conversion_function,
                mapped_choice=mapped_choice,
                log_ref=f'ATProperty#{property_value.id}',
            )
            if defaults is not None:
                desired[attr.id] = (attr, defaults)

    return desired


def sync_autotrade_product_attributes(
    *,
    product,
    part: ATPart,
    properties: list[ATProperty],
    condition_choice: AttributeChoice | None = None,
    category_attr_cache: dict | None = None,
) -> int:
    """Синхронизирует характеристики AutoTrade с товаром каталога.

    condition_choice и category_attr_cache опциональны и разделяются между вызовами
    в рамках одного ETL-прогона, чтобы не делать лишних запросов к БД.
    """
    if category_attr_cache is None:
        category_attr_cache = {}

    cat_id = product.category_id or 0
    if cat_id not in category_attr_cache:
        category_attr_cache[cat_id] = get_available_attribute_ids(product)

    desired = _collect_desired_attributes(part, properties, condition_choice, category_attr_cache[cat_id])
    return sync_product_attribute_values(product, desired)
