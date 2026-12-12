from typing import BinaryIO

from xml.etree.ElementTree import Element, tostring, SubElement

from django.utils import timezone
from django.db.models import Prefetch
from django.utils.html import strip_tags

from catalog.models import Product, Category, ProductAttributeValue

from .feed_common import xml_text, write_entries, clean_xml_text, products_for_feed
from .product_data import product_gtin, product_images, manufacturer_part_number
from .frontend_urls import site_url, product_path


CONDITION_QUALITY = 'Качество товара (YML)'
CONDITION_REASON = 'Описание состояния товара (YML)'
INCLUDE_USED_PRODUCTS = True


def _shop(categories) -> bytes:
    shop = Element('shop')
    xml_text(shop, 'name', 'ДВИГ.РУ')
    xml_text(shop, 'company', 'ООО «Двиг.Ру»')
    xml_text(shop, 'url', site_url())
    SubElement(SubElement(shop, 'currencies'), 'currency', id='RUR', rate='1')
    category_list = SubElement(shop, 'categories')
    ids_by_path = {}
    for category in categories:
        node = SubElement(category_list, 'category', id=str(category.pk))
        node.text = clean_xml_text(category.name)
        if parent_id := ids_by_path.get(category.path[: -Category.steplen]):
            node.set('parentId', str(parent_id))
        ids_by_path[category.path] = category.pk
    return tostring(shop, encoding='utf-8').removesuffix(b'</shop>')


def yandex_offer(product: Product) -> Element | None:
    """Формирует предложение Яндекса с обязательным описанием и ограничениями длины"""

    if product.is_used and not INCLUDE_USED_PRODUCTS:
        return None
    images = product_images(product)
    title = clean_xml_text(strip_tags(product.name))[:150]
    if not images or not title:
        return None

    condition = None
    if product.is_used or product.is_discounted:
        values = {value.attribute.name: value.value_string.strip() for value in product.yml_condition}
        quality, reason = values.get(CONDITION_QUALITY), values.get(CONDITION_REASON)
        if quality not in ('perfect', 'excellent', 'good') or not reason:
            return None
        condition = Element('condition', type='preowned' if product.is_used else 'reduction')
        xml_text(condition, 'quality', quality)
        xml_text(condition, 'reason', reason)

    offer = Element('offer', id=str(product.pk), available='true')
    xml_text(offer, 'name', title)
    xml_text(offer, 'url', site_url(product_path(product)))
    xml_text(offer, 'price', product.min_price)
    xml_text(offer, 'currencyId', 'RUR')
    xml_text(offer, 'categoryId', product.category_id)
    for image in images[:10]:
        xml_text(offer, 'picture', image)
    description = clean_xml_text(strip_tags(product.description or ''))[:3000]
    xml_text(offer, 'description', description or title)
    if product.brand_id:
        xml_text(offer, 'vendor', product.brand.name)
    if mpn := manufacturer_part_number(product):
        xml_text(offer, 'vendorCode', mpn)
    if gtin := product_gtin(product):
        xml_text(offer, 'barcode', gtin)
    if condition is not None:
        offer.append(condition)
    return offer


def write_yandex_feed(output: BinaryIO) -> tuple[int, int]:
    products = products_for_feed(
        Prefetch(
            'attribute_values',
            queryset=ProductAttributeValue.objects.filter(
                attribute__name__in=(CONDITION_QUALITY, CONDITION_REASON), attribute__is_active=True
            )
            .exclude(value_string__isnull=True)
            .select_related('attribute'),
            to_attr='yml_condition',
        ),
    )
    started_at = timezone.now().isoformat(timespec='seconds')
    output.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<yml_catalog date="{started_at}">'.encode())
    output.write(_shop(Category.objects.only('id', 'path', 'name').order_by('path')))
    output.write(b'<offers>')
    counts = write_entries(output, products, yandex_offer)
    output.write(b'</offers></shop></yml_catalog>')
    return counts
