from typing import BinaryIO

from decimal import Decimal, ROUND_CEILING
from xml.etree.ElementTree import Element, tostring

from django.db.models import F, Sum, OuterRef, Prefetch, Subquery, CharField, IntegerField
from django.db.models.functions import Coalesce
from django.templatetags.static import static

from seller.models import SellerTypeChoices
from catalog.models import (
    Picture,
    Product,
    ProductStock,
    ProductAnalogue,
    ProductAttributeValue,
    ProductRelationTypeChoices,
)
from suppliers.rossko.models import RSProduct
from suppliers.rossko.analogues import is_pair_detail
from suppliers.forum_auto.models import FAProduct


_DROM_EXCLUDED_PART_TYPE_NAMES: tuple[str, ...] = (
    'Боковое стекло',
    'Заднее стекло',
    'Лобовое стекло',
    'Стекло боковое',
    'Стекло боковой',
    'Стекло заднее',
    'Стекло кузова',
    'Стекло лобовое',
    'Стекло люка',
    'Стекло панорамной',
    'Стекло перегородки',
    'Стекло форточки',
)
_DROM_EXCLUDED_PRODUCT_NAME_PREFIXES: tuple[str, ...] = tuple(
    name.casefold().replace('ё', 'е') for name in _DROM_EXCLUDED_PART_TYPE_NAMES
)

DROM_POSITION_ATTRIBUTE_TAGS: dict[str, str] = {
    'Место установки (слева/справа)': 'lr',
    'Расположение (Справа/Слева)': 'lr',
    'Место установки (перед/зад)': 'fr',
    'Расположение (Спереди/Сзади)': 'fr',
    'Место установки (верх/низ)': 'ud',
    'Расположение (Сверху/Снизу)': 'ud',
}
DROM_COUNTRY_ATTRIBUTE_NAME: str = 'Страна'
DROM_CONDITION_ATTRIBUTE_NAME: str = 'Состояние'
_DROM_ROSSKO_ANALOGUE_SECTIONS: tuple[str, ...] = ('crosses', 'originals')
_DROM_QUERY_CHUNK_SIZE = 500
_DROM_XML_HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n<offers>'
_DROM_XML_FOOTER = '</offers>'
DROM_POSITION_VALUES: dict[str, dict[str, str]] = {
    'lr': {
        'слева': 'лево',
        'левый': 'лево',
        'левая': 'лево',
        'левое': 'лево',
        'левые': 'лево',
        'лево': 'лево',
        'справа': 'право',
        'правый': 'право',
        'правая': 'право',
        'правое': 'право',
        'правые': 'право',
        'право': 'право',
    },
    'fr': {
        'спереди': 'перед',
        'перед': 'перед',
        'передний': 'перед',
        'передняя': 'перед',
        'переднее': 'перед',
        'передние': 'перед',
        'сзади': 'зад',
        'зад': 'зад',
        'задний': 'зад',
        'задняя': 'зад',
        'заднее': 'зад',
        'задние': 'зад',
    },
    'ud': {
        'сверху': 'верх',
        'верх': 'верх',
        'верхний': 'верх',
        'верхняя': 'верх',
        'верхнее': 'верх',
        'верхние': 'верх',
        'снизу': 'низ',
        'низ': 'низ',
        'нижний': 'низ',
        'нижняя': 'низ',
        'нижнее': 'низ',
        'нижние': 'низ',
    },
}


def _normalize_position_value(value: str | None) -> str:
    return ' '.join(str(value or '').replace('ё', 'е').casefold().strip().split())


def _build_xml_element(tag: str, text: str | None = None) -> Element:
    el = Element(tag)
    if text is not None:
        el.text = str(text)
    return el


def _build_cdata_element(tag: str, text: str | None, cdata_values: dict[str, str]) -> Element:
    el = Element(tag)
    if text is not None:
        key = f'__DVIG_CDATA_{len(cdata_values)}__'
        cdata_values[key] = f'<![CDATA[{str(text).replace("]]>", "]]]]><![CDATA[>")}]]>'
        el.text = key
    return el


def _get_product_position_tags(product: Product) -> dict[str, str]:
    """Возвращает XML-теги расположения Drom по характеристикам товара"""

    tags = {}
    for attribute_value in getattr(product, 'drom_attribute_values', []):
        tag_name = DROM_POSITION_ATTRIBUTE_TAGS.get(attribute_value.attribute.name)
        if not tag_name or tag_name in tags:
            continue

        raw_value = (
            attribute_value.value_choice.value if attribute_value.value_choice_id else attribute_value.get_value()
        )
        normalized_value = _normalize_position_value(raw_value)
        drom_value = DROM_POSITION_VALUES[tag_name].get(normalized_value)
        if drom_value:
            tags[tag_name] = drom_value

    return tags


def _get_product_country(product: Product) -> str | None:
    """Возвращает страну производства товара из характеристики каталога"""

    return _get_product_attribute_value(product, DROM_COUNTRY_ATTRIBUTE_NAME)


def _get_product_condition(product: Product) -> str:
    return _get_product_attribute_value(product, DROM_CONDITION_ATTRIBUTE_NAME) or 'Новый'


def _get_product_attribute_value(product: Product, attribute_name: str) -> str | None:
    for attribute_value in getattr(product, 'drom_attribute_values', []):
        if attribute_value.attribute.name != attribute_name:
            continue

        value = attribute_value.value_choice.value if attribute_value.value_choice_id else attribute_value.get_value()
        return str(value).strip() or None

    return None


def _format_number(value: float) -> str:
    return f'{value:g}' if isinstance(value, float) else str(value)


def _get_attribute_unit_suffix(attribute_value: ProductAttributeValue) -> str:
    unit = attribute_value.attribute.unit
    if not unit:
        return ''

    if unit.symbol:
        return unit.symbol.strip()

    unit_name = unit.name.strip()
    if not unit_name or unit_name.casefold() == 'без единицы':
        return ''

    return f' {unit_name}'


def _format_product_attribute_description_value(attribute_value: ProductAttributeValue) -> str | None:
    value = attribute_value.value_choice.value if attribute_value.value_choice_id else attribute_value.get_value()
    if value is None or value == '':
        return None

    if isinstance(value, bool):
        value_text = _format_bool(value)
    elif isinstance(value, int | float):
        value_text = _format_number(value)
    else:
        value_text = str(value).strip()

    if not value_text:
        return None

    return f'{value_text}{_get_attribute_unit_suffix(attribute_value)}'


def _get_product_attribute_description_lines(product: Product) -> list[str]:
    lines = []
    for attribute_value in getattr(product, 'drom_attribute_values', []):
        value = _format_product_attribute_description_value(attribute_value)
        if value:
            lines.append(f'{attribute_value.attribute.name} - {value}')

    return lines


def _build_product_description(product: Product) -> str:
    attribute_lines = _get_product_attribute_description_lines(product)
    if not attribute_lines:
        return product.description or ''

    attributes_description = '\n'.join(attribute_lines)
    if not product.description:
        return attributes_description

    return f'{product.description.rstrip()}\n\n{attributes_description}'


def _format_bool(value: bool | None) -> str:
    return 'Да' if value else 'Нет'


def _analogue_key(brand: str, article: str) -> tuple[str, str]:
    normalized_article = ''.join(character for character in article.casefold() if character.isalnum())
    return brand.casefold().strip(), normalized_article


def _get_product_analogue_strings(product: Product) -> list[str]:
    analogues: dict[tuple[str, str], str] = {}

    for entry in getattr(product, 'drom_analogues', []):
        brand = entry.analogue.brand.name.strip()
        article = entry.analogue.sku.strip()
        if brand and article:
            analogues[_analogue_key(brand, article)] = f'{brand} {article}'

    for rossko_product in getattr(product, 'drom_rossko_products', []):
        raw_crosses = rossko_product.raw_crosses
        if not isinstance(raw_crosses, dict):
            continue

        for section in _DROM_ROSSKO_ANALOGUE_SECTIONS:
            for cross in raw_crosses.get(section) or []:
                if not isinstance(cross, dict) or is_pair_detail(cross):
                    continue

                brand = str(cross.get('brandName') or '').strip()
                article = str(cross.get('partNumber') or '').strip()
                if brand and article:
                    analogues.setdefault(_analogue_key(brand, article), f'{brand} {article}')

    return list(analogues.values())


def _get_product_applicability(product: Product) -> str:
    sources = [
        *getattr(product, 'drom_rossko_products', []),
        *getattr(product, 'drom_forum_auto_products', []),
    ]
    return '\n'.join(
        dict.fromkeys(
            source.applicability.strip() for source in sources if source.applicability and source.applicability.strip()
        )
    )


def _get_product_name(product: Product, applicability: str) -> str:
    forum_auto_products = getattr(product, 'drom_forum_auto_products', [])
    name = forum_auto_products[0].name.strip() if forum_auto_products else product.name
    applicability = ' '.join(applicability.split())
    return f'{name} {applicability}'.rstrip()[:255]


def _is_glass_product_name(name: str) -> bool:
    normalized = ' '.join(name.casefold().replace('ё', 'е').split())
    return normalized.startswith(_DROM_EXCLUDED_PRODUCT_NAME_PREFIXES)


def _get_product_properties(product: Product) -> str:
    return ', '.join(
        f'{attribute_value.attribute.name}: {value}'
        for attribute_value in getattr(product, 'drom_attribute_values', [])
        if (value := _format_product_attribute_description_value(attribute_value)) is not None
    )


def _iter_drom_offer_xml(city_id: int, *, only_with_photos: bool = False):
    """Потоково возвращает XML отдельных предложений Дрома"""

    available_stocks = ProductStock.objects.available().filter(
        product_id=OuterRef('pk'),
        warehouse__seller_branch__city_id=city_id,
    )
    # Для Москвы лимит объявлений позволяет публиковать только ассортимент Autotrade
    if city_id == 2:
        available_stocks = available_stocks.filter(warehouse__supplier_code='autotrade')
    cheapest_stock = available_stocks.order_by('wholesale_price', 'warehouse_id')
    total_quantity = (
        available_stocks.order_by()
        .values('product_id')
        .annotate(value=Sum(F('qty') - F('reserved_qty')))
        .values('value')
    )
    attribute_values_queryset = ProductAttributeValue.objects.select_related(
        'attribute__unit', 'value_choice'
    ).order_by('attribute__sort_order', 'attribute__name')

    products = (
        Product.objects.filter(is_active=True, seller__is_active=True)
        .exclude(seller__type=SellerTypeChoices.INDIVIDUAL)
        .exclude(part_type__name__in=_DROM_EXCLUDED_PART_TYPE_NAMES)
        .select_related('brand')
        .prefetch_related(
            'pictures',
            Prefetch('attribute_values', queryset=attribute_values_queryset, to_attr='drom_attribute_values'),
            Prefetch(
                'analogue_entries',
                queryset=ProductAnalogue.objects.filter(
                    is_active=True,
                    analogue__is_active=True,
                    analogue__brand__isnull=False,
                    relation_type__in=(ProductRelationTypeChoices.CROSS, ProductRelationTypeChoices.REPLACE),
                )
                .select_related('analogue__brand')
                .order_by('analogue__brand__name', 'analogue__sku'),
                to_attr='drom_analogues',
            ),
            Prefetch(
                'products',
                queryset=RSProduct.objects.only('id', 'applicability', 'product_id', 'raw_crosses'),
                to_attr='drom_rossko_products',
            ),
            Prefetch(
                'faproduct_set',
                queryset=FAProduct.objects.only('id', 'name', 'applicability', 'product_id').order_by('id'),
                to_attr='drom_forum_auto_products',
            ),
        )
        .annotate(
            total_qty=Coalesce(Subquery(total_quantity, output_field=IntegerField()), 0),
            min_wholesale=Subquery(
                cheapest_stock.values('wholesale_price')[:1],
                output_field=IntegerField(),
            ),
            drom_supplier=Subquery(
                cheapest_stock.values('warehouse__organization_name')[:1],
                output_field=CharField(),
            ),
            drom_supplier_inn=Subquery(
                cheapest_stock.values('warehouse__organization_inn')[:1],
                output_field=CharField(),
            ),
            drom_warehouse=Subquery(
                cheapest_stock.values('warehouse__address')[:1],
                output_field=CharField(),
            ),
        )
        .filter(total_qty__gt=0, min_wholesale__gt=2000)
        .order_by('id')
    )
    if only_with_photos:
        products = products.filter(pk__in=Picture.objects.values('product_id'))

    for product in products.iterator(chunk_size=_DROM_QUERY_CHUNK_SIZE):
        if _is_glass_product_name(product.name):
            continue
        total_qty: int = product.total_qty
        wholesale: int = product.min_wholesale

        applicability = _get_product_applicability(product)
        name = _get_product_name(product, applicability)

        # Цена до скидки: ceil(опт × 1.23 / 0.93)
        price_before: int = int(
            (Decimal(str(wholesale)) * Decimal('1.23') / Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)
        )
        # Цена со скидкой: ceil(цена_до_скидки × 0.93)
        # price_discounted: int = int(
        #     (Decimal(str(price_before)) * Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)
        # )

        # Фотографии
        pictures = product.pictures.all()
        photo_urls: list[str] = (
            [p.image.url for p in pictures if p.image] if pictures else [static('img/no-image.webp')]
        )
        photos: str = ','.join(photo_urls) if photo_urls else ''

        analogue_strings = _get_product_analogue_strings(product)

        description = product.description  # _build_product_description(product)

        offer = Element('offer')
        cdata_values: dict[str, str] = {}

        offer.append(_build_xml_element('id', str(product.id)))
        offer.append(_build_xml_element('oem', product.legacy_oem))
        offer.append(_build_xml_element('article', product.sku or ''))
        offer.append(_build_xml_element('manufacturer', product.brand.name if product.brand else ''))
        offer.append(_build_xml_element('name', name))
        offer.append(_build_xml_element('properties', _get_product_properties(product)))
        offer.append(_build_xml_element('applicability', applicability))
        offer.append(_build_cdata_element('description', description, cdata_values))
        offer.append(_build_xml_element('analogs', ', '.join(analogue_strings)))
        offer.append(_build_xml_element('price', str(price_before)))
        offer.append(_build_xml_element('price_discounted', '7%'))  # str(price_discounted)
        offer.append(_build_xml_element('quantity', str(total_qty)))
        offer.append(_build_xml_element('condition', _get_product_condition(product)))
        offer.append(_build_xml_element('original', _format_bool(True)))  # product.is_original
        offer.append(_build_xml_element('discounted', _format_bool(product.is_discounted)))
        offer.append(_build_xml_element('photos', photos))
        offer.append(_build_xml_element('delivery', 'Есть'))
        offer.append(_build_xml_element('pickup', 'Есть'))
        offer.append(_build_xml_element('available', _format_bool(total_qty > 0)))

        if country := _get_product_country(product):
            offer.append(_build_xml_element('country', country))

        position_tags = _get_product_position_tags(product)
        for tag_name in ('lr', 'fr', 'ud'):
            if tag_value := position_tags.get(tag_name):
                offer.append(_build_xml_element(tag_name, tag_value))

        offer.append(_build_xml_element('supplier', product.drom_supplier))
        offer.append(_build_xml_element('supplier_inn', product.drom_supplier_inn))
        offer.append(_build_xml_element('sklad', product.drom_warehouse))

        offer_xml = tostring(offer, encoding='unicode')
        for key, value in cdata_values.items():
            offer_xml = offer_xml.replace(key, value)
        yield offer_xml


def generate_drom_feed(city_id: int, *, only_with_photos: bool = False) -> str:
    """Генерирует XML-фид для Дрома одной строкой для совместимости"""

    return (
        _DROM_XML_HEADER + ''.join(_iter_drom_offer_xml(city_id, only_with_photos=only_with_photos)) + _DROM_XML_FOOTER
    )


def write_drom_feed(city_id: int, file: BinaryIO, *, only_with_photos: bool = False) -> tuple[int, int]:
    """Потоково записывает XML-фид и возвращает число товаров и размер"""

    size = file.write(_DROM_XML_HEADER.encode('utf-8'))
    product_count = 0
    for offer_xml in _iter_drom_offer_xml(city_id, only_with_photos=only_with_photos):
        data = offer_xml.encode('utf-8')
        file.write(data)
        size += len(data)
        product_count += 1
    size += file.write(_DROM_XML_FOOTER.encode('utf-8'))
    return product_count, size
