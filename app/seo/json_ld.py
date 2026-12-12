from django.conf import settings
from django.utils.html import strip_tags

from common.choices import WeekdayChoices

from .context import SEOContext
from .product_data import product_gtin, product_images, product_availability, manufacturer_part_number
from .frontend_urls import (
    site_url,
    home_path,
    seller_path,
    product_path,
    category_path,
)


def website_json_ld() -> dict:
    url = site_url('').rstrip('/')
    return {
        '@context': 'https://schema.org',
        '@type': 'WebSite',
        '@id': f'{url}/#website',
        'url': url,
        'name': 'ДВИГ.РУ — интернет-магазин автозапчастей',
        'publisher': {'@id': f'{url}/#organization'},
        'inLanguage': 'ru-RU',
    }


def organization_json_ld() -> dict:
    url = site_url('').rstrip('/')
    data = {
        '@context': 'https://schema.org',
        '@type': ['Organization', 'OnlineStore'],
        '@id': f'{url}/#organization',
        'name': 'ДВИГ.РУ',
        'legalName': 'ООО «Двиг.Ру»',
        'url': url,
        'logo': f'{settings.STATIC_URL}img/logo_green.svg',
        'contactPoint': {
            '@type': 'ContactPoint',
            'contactType': 'Поддержка покупателей',
            'email': f'help@{settings.DOMAIN}',
            'telephone': '+78007778939',
            'url': site_url('/help/contacts'),
        },
        'areaServed': {'@type': 'Country', 'name': 'Russia'},
        'currenciesAccepted': 'RUB',
    }
    data['hasMerchantReturnPolicy'] = {
        '@type': 'MerchantReturnPolicy',
        'applicableCountry': 'RU',
        'merchantReturnLink': site_url('/help/returns'),
    }
    data['hasShippingService'] = {
        '@type': 'ShippingService',
        '@id': f'{url}/#shipping-service',
        'name': 'Доставка по России',
        'description': 'Отправляем заказы по России транспортными компаниями.',
        # TODO: добавить 'url' со ссылкой на публичную страницу доставки ДВИГ.
        # TODO: разместить на странице ссылки на тарифы и калькуляторы перевозчиков.
        'shippingConditions': {
            '@type': 'ShippingConditions',
            'shippingDestination': {'@type': 'DefinedRegion', 'addressCountry': 'RU'},
            # TODO: добавить shippingRate и transitTime, когда будут опубликованы применимые тарифы и сроки.
        },
    }
    return data


def page_json_ld(
    *, url: str, page_type: str, name: str, description: str, breadcrumb: dict | None, main_entity: dict | None
) -> dict:
    website_url = site_url()
    data = {
        '@context': 'https://schema.org',
        '@type': page_type,
        '@id': f'{url}#webpage',
        'url': url,
        'name': name,
        'description': description,
        'inLanguage': 'ru-RU',
        'isPartOf': {'@id': f'{website_url}#website'},
    }
    if breadcrumb:
        data['breadcrumb'] = {'@id': breadcrumb['@id']}
    if main_entity and '@id' in main_entity:
        data['mainEntity'] = {'@id': main_entity['@id']}
    return data


def breadcrumb_json_ld(items: list[tuple[str, str]], *, page_url: str) -> dict | None:
    if len(items) < 2:
        return None

    return {
        '@context': 'https://schema.org',
        '@type': 'BreadcrumbList',
        '@id': f'{page_url}#breadcrumb',
        'itemListElement': [
            {'@type': 'ListItem', 'position': position, 'name': name, 'item': url}
            for position, (name, url) in enumerate(items, start=1)
        ],
    }


def breadcrumb_items(ctx: SEOContext) -> list[tuple[str, str]]:
    items = [('Главная', site_url(home_path()))]
    category = ctx.product.category if ctx.product else ctx.category
    category = category or (ctx.part_type.category if ctx.part_type else None)
    if category:
        items.extend((ancestor.name, site_url(category_path(ancestor))) for ancestor in category.get_all_ancestors())
    if ctx.product:
        items.append((ctx.product.name, ctx.canonical_url or site_url(product_path(ctx.product))))
    elif ctx.canonical_url and items[-1][1] != ctx.canonical_url:
        current = next(
            (
                value
                for value in (
                    ctx.complectation,
                    ctx.modification,
                    ctx.engine,
                    ctx.body,
                    ctx.generation,
                    ctx.model,
                    ctx.mark,
                    ctx.brand,
                    ctx.part_type,
                )
                if value
            ),
            None,
        )
        name = getattr(current, 'name', str(current)) if current else 'Каталог автозапчастей'
        items.append((name, ctx.canonical_url))
    return items


def pickup_place_json_ld(point) -> dict:
    place = {
        '@type': 'Place',
        '@id': site_url(f'/#pickup-point-{point.pk}'),
        'name': point.name,
        'address': {
            '@type': 'PostalAddress',
            'streetAddress': point.address,
            'addressLocality': point.city.name,
            'addressRegion': point.city.region.name,
            'addressCountry': point.city.region.country.iso_code,
        },
        'geo': {'@type': 'GeoCoordinates', 'latitude': point.location.y, 'longitude': point.location.x},
    }
    if point.phone:
        place['telephone'] = point.phone
    if point.point_type and point.point_type.is_active:
        place['additionalProperty'] = {'@type': 'PropertyValue', 'name': 'Сеть ПВЗ', 'value': point.point_type.name}
    hours = [
        {
            '@type': 'OpeningHoursSpecification',
            'dayOfWeek': f'https://schema.org/{WeekdayChoices(slot.weekday).name.title()}',
            'opens': slot.opens_at.isoformat(timespec='minutes'),
            'closes': slot.closes_at.isoformat(timespec='minutes'),
        }
        for slot in point.working_hours.all()
        if not slot.is_closed and slot.opens_at is not None and slot.closes_at is not None
    ]
    if hours:
        place['openingHoursSpecification'] = hours
    return place


def product_json_ld(ctx: SEOContext, *, pickup_points=()) -> dict:
    product = ctx.product
    images = product_images(product)
    data = {
        '@context': 'https://schema.org',
        '@type': 'Product',
        'name': product.name,
        'description': strip_tags(product.description or '').strip() or product.name,
        'sku': product.sku,
        'category': ' > '.join(product.category.get_all_ancestors_name()),
        'itemCondition': 'https://schema.org/UsedCondition' if product.is_used else 'https://schema.org/NewCondition',
        'additionalProperty': [
            {
                '@type': 'PropertyValue',
                'name': 'Состояние',
                'value': 'Б/У' if product.is_used else 'Новое',
            }
        ],
    }
    if images:
        data['image'] = images
    if mpn := manufacturer_part_number(product):
        data['mpn'] = mpn
    if gtin := product_gtin(product):
        data[f'gtin{len(gtin)}'] = gtin
    for code in product.effective_oem_codes:
        data['additionalProperty'].append({'@type': 'PropertyValue', 'name': 'OEM', 'value': code})
    if product.brand_id:
        data['brand'] = {'@type': 'Brand', 'name': product.brand.name}
    if ctx.canonical_url:
        data['url'] = ctx.canonical_url
        data['@id'] = f'{ctx.canonical_url}#product'
    price, available = product_availability(product)
    if price:
        offer = {
            '@type': 'Offer',
            'price': price,
            'priceCurrency': 'RUB',
            'availability': 'https://schema.org/InStock' if available else 'https://schema.org/OutOfStock',
            'itemCondition': data['itemCondition'],
            'seller': {
                '@type': 'Organization',
                'name': product.seller.name,
                'url': site_url(seller_path(product.seller)),
            },
        }
        if ctx.canonical_url:
            offer['url'] = ctx.canonical_url
        if available and pickup_points:
            offer['availableAtOrFrom'] = [pickup_place_json_ld(point) for point in pickup_points]
        data['offers'] = offer
    return data
