"""Синхронизация характеристик Rossko в catalog.ProductAttributeValue.

Использует общий движок suppliers.common.attribute_sync: здесь только сборка `desired`
из RSCharacteristic + RSCharacteristicValueMapping конкретного поставщика.
"""

import logging

from catalog.models import AttributeChoice
from suppliers.common.normalizers import normalize_source_value
from suppliers.common.attribute_sync import (
    is_attribute_available,
    get_available_attribute_ids,
    sync_product_attribute_values,
    build_mapped_property_defaults,
)

from .models import RSCharacteristic, RSCharacteristicValueMapping


logger = logging.getLogger(__name__)


def get_characteristic_value_mappings(
    characteristics: list[RSCharacteristic],
) -> dict[tuple[int, str], AttributeChoice]:
    """Маппинги значений enum по (key_id, нормализованное_значение)"""

    key_ids = {characteristic.key_id for characteristic in characteristics if characteristic.key_id}
    if not key_ids:
        return {}

    mappings = (
        RSCharacteristicValueMapping.objects.filter(key_id__in=key_ids, is_active=True)
        .select_related('attribute_choice', 'attribute_choice__attribute')
        .order_by('key_id', 'source_value_normalized')
    )
    return {(mapping.key_id, mapping.source_value_normalized): mapping.attribute_choice for mapping in mappings}


def _collect_desired_attributes(
    characteristics: list[RSCharacteristic],
    category_attribute_ids: set[int],
) -> dict[int, tuple]:
    desired: dict[int, tuple] = {}
    if not characteristics:
        return desired

    value_mappings = get_characteristic_value_mappings(characteristics)
    for characteristic in characteristics:
        key = characteristic.key
        if not key.attribute_id:
            continue

        attribute = key.attribute
        if not is_attribute_available(attribute=attribute, category_attribute_ids=category_attribute_ids):
            continue

        mapped_choice = value_mappings.get((key.id, normalize_source_value(characteristic.value)))
        defaults = build_mapped_property_defaults(
            attribute=attribute,
            raw_value=characteristic.value,
            conversion_function=key.conversion_function,
            mapped_choice=mapped_choice,
            log_ref=f'RSCharacteristic#{characteristic.id}',
        )
        if defaults is not None:
            desired[attribute.id] = (attribute, defaults)

    return desired


def sync_rossko_product_attributes(
    *,
    product,
    characteristics: list[RSCharacteristic],
    category_attr_cache: dict | None = None,
) -> int:
    """Синхронизирует характеристики Rossko товара каталога.

    product — catalog.Product; characteristics — строки RSCharacteristic исходного RSProduct
    с prefetch key + key.attribute. category_attr_cache разделяется между товарами прогона.
    """
    if category_attr_cache is None:
        category_attr_cache = {}

    cat_id = product.category_id or 0
    if cat_id not in category_attr_cache:
        category_attr_cache[cat_id] = get_available_attribute_ids(product)

    desired = _collect_desired_attributes(characteristics, category_attr_cache[cat_id])
    return sync_product_attribute_values(product, desired)


def get_characteristics_by_product(product_ids: list[int]) -> dict[int, list[RSCharacteristic]]:
    """rs_product_id → характеристики с prefetch типа и атрибута каталога"""

    from collections import defaultdict

    characteristics_by_product: dict[int, list[RSCharacteristic]] = defaultdict(list)
    characteristics = (
        RSCharacteristic.objects.filter(
            product_id__in=product_ids,
            is_active=True,
            key__attribute__isnull=False,
        )
        .select_related('key', 'key__attribute')
        .order_by('product_id', 'key_id')
    )
    for characteristic in characteristics:
        characteristics_by_product[characteristic.product_id].append(characteristic)

    return characteristics_by_product
