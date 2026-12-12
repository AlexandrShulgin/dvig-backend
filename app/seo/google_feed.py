from typing import BinaryIO

from xml.etree.ElementTree import Element, tostring

from django.utils.html import strip_tags

from catalog.models import Product

from .feed_common import xml_text, write_entries, clean_xml_text, products_for_feed
from .product_data import product_gtin, product_images, manufacturer_part_number
from .frontend_urls import site_url, product_path


GOOGLE_NAMESPACE = 'http://base.google.com/ns/1.0'


def google_item(product: Product) -> Element | None:
    # По одной отметке об уценке нельзя определить состояние для Google.
    if product.is_discounted and not product.is_used:
        return None
    images = product_images(product)
    title = clean_xml_text(strip_tags(product.name))[:150]
    if not images or not title:
        return None

    item = Element('item')
    xml_text(item, 'g:id', product.pk)
    xml_text(item, 'g:title', title)
    description = clean_xml_text(strip_tags(product.description or ''))[:5000]
    xml_text(item, 'g:description', description or title)
    xml_text(item, 'g:link', site_url(product_path(product)))
    xml_text(item, 'g:image_link', images[0])
    for image in images[1:11]:
        xml_text(item, 'g:additional_image_link', image)
    xml_text(item, 'g:availability', 'in_stock')
    xml_text(item, 'g:price', f'{product.min_price} RUB')
    xml_text(item, 'g:condition', 'used' if product.is_used else 'new')
    if product.brand_id and len(product.brand.name) <= 70:
        xml_text(item, 'g:brand', product.brand.name)
    if (mpn := manufacturer_part_number(product)) and len(mpn) <= 70:
        xml_text(item, 'g:mpn', mpn)
    if gtin := product_gtin(product):
        xml_text(item, 'g:gtin', gtin)
    return item


def write_google_feed(output: BinaryIO) -> tuple[int, int]:
    channel = Element('channel')
    xml_text(channel, 'title', 'ДВИГ.РУ')
    xml_text(channel, 'link', site_url())
    xml_text(channel, 'description', 'Автозапчасти ДВИГ.РУ')
    output.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:g="{GOOGLE_NAMESPACE}">'.encode())
    output.write(tostring(channel, encoding='utf-8').removesuffix(b'</channel>'))
    counts = write_entries(output, products_for_feed(), google_item)
    output.write(b'</channel></rss>')
    return counts
