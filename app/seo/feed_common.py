import re

from xml.etree.ElementTree import tostring, SubElement

from catalog.models import Product

from .product_data import seo_product_prefetches


INVALID_XML_TEXT = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def clean_xml_text(value: object) -> str:
    return INVALID_XML_TEXT.sub('', str(value)).strip()


def xml_text(parent, tag: str, value: object) -> None:
    SubElement(parent, tag).text = clean_xml_text(value)


def products_for_feed(*prefetches):
    return (
        Product.objects.filter(
            is_active=True, seller__is_active=True, category__is_active=True, in_stock=True, min_price__gt=0
        )
        .select_related('brand')
        .prefetch_related(*seo_product_prefetches(), *prefetches)
        .order_by('pk')
    )


def write_entries(output, products, build_entry) -> tuple[int, int]:
    exported = skipped = 0
    for product in products.iterator(chunk_size=500):
        if (entry := build_entry(product)) is None:
            skipped += 1
            continue
        output.write(tostring(entry, encoding='utf-8'))
        exported += 1
    return exported, skipped
