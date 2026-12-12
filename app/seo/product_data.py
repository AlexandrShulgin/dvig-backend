from urllib.parse import urljoin, urlsplit

from django.db.models import Prefetch

from catalog.models import Picture, ProductStock, ProductAttributeValue
from catalog.schemas import ProductAvailabilitySchema
from order.receiving import pickup_points_by_stock

from .frontend_urls import site_url


def product_availability(product) -> tuple[int | None, bool]:
    price = ProductAvailabilitySchema.resolve_min_price(product)
    available = bool(
        price and product.is_active and product.seller.is_active and ProductAvailabilitySchema.resolve_in_stock(product)
    )
    return price, available


def product_pickup_points(product, *, price, city):
    """Возвращает сетевые ПВЗ, в которых можно получить предложение по указанной цене"""
    stocks = ProductStock.objects.available().filter(product=product, price=price).select_related('product')
    if city is not None:
        stocks = stocks.filter(pk=product.selected_stock_id)
    points = {
        point.pk: point
        for options in pickup_points_by_stock(stocks, city_id=city.pk if city else None).values()
        for point in options['network_pickup_points']
    }
    return sorted(points.values(), key=lambda point: point.pk)


def seo_product_prefetches():
    return [
        Prefetch('pictures', queryset=Picture.objects.filter(is_active=True).exclude(image=''), to_attr='seo_pictures'),
        Prefetch(
            'attribute_values',
            queryset=ProductAttributeValue.objects.filter(
                attribute__name__in=('GTIN', 'EAN', 'EAN-13', 'Штрихкод'), attribute__is_active=True
            ).exclude(value_string__isnull=True),
            to_attr='seo_barcodes',
        ),
    ]


def product_images(product) -> list[str]:
    pictures = getattr(product, 'seo_pictures', None)
    if pictures is None:
        pictures = product.pictures.all()
    images = [picture.image.url for picture in pictures if picture.is_active and picture.image]
    return [urljoin(site_url(), url) for url in images if urlsplit(url).scheme in ('', 'http', 'https')]


def manufacturer_part_number(product) -> str:
    if not product.brand_id:
        return ''
    # JapanCar использует внутренний идентификатор объявления вместо артикула производителя.
    if product.sku.startswith('JC_'):
        return next(iter(product.effective_oem_codes), '') if product.is_original else ''
    return product.sku.strip()


def product_gtin(product) -> str:
    valid = set()
    for attribute in getattr(product, 'seo_barcodes', ()):
        value = attribute.value_string.strip()
        if len(value) in (8, 12, 13, 14) and value.isascii() and value.isdigit() and int(value):
            checksum = sum(int(digit) * (1 if index % 2 == 0 else 3) for index, digit in enumerate(reversed(value)))
            if checksum % 10 == 0:
                valid.add(value)
    return valid.pop() if len(valid) == 1 else ''
