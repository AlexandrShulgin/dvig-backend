"""Выбор ближайшего доступного предложения для города пользователя"""

from django.db.models import Q, Case, When, Value, Exists, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.contrib.gis.db.models.functions import Distance

from geo.models import City
from seller.models import Warehouse
from order.receiving import is_direct_pickup, pickup_points_by_stock, pickup_warehouse_filter
from transport_companies.common.models import CarrierPickupPoint

from .models import ProductStock

from ninja.errors import HttpError


def get_catalog_city(city_id, quantity=1):
    if quantity < 1:
        raise HttpError(422, 'Количество должно быть больше нуля')
    if city_id is None:
        return None
    city = City.objects.select_related('region').filter(pk=city_id, is_active=True).first()
    if city is None:
        raise HttpError(404, 'Город не найден')
    return city


def city_stocks(*, city, quantity=1):
    """Сначала город пользователя, затем ближайший город, цена и стабильный ID"""

    warehouses = (
        Warehouse.objects.filter(is_active=True)
        .filter(
            Q(seller_branch__isnull=True)
            | Q(
                seller_branch__is_active=True,
                seller_branch__city__is_active=True,
                seller_branch__city__region__country_id=city.region.country_id,
            ),
        )
        .annotate(distance=Distance(Coalesce('seller_branch__city__location', 'location'), city.location))
    )
    distances = {
        pk: (origin != city.pk, distance.m if distance is not None else float('inf'))
        for pk, origin, distance in warehouses.values_list('pk', 'seller_branch__city_id', 'distance')
    }
    priorities = {value: rank for rank, value in enumerate(sorted(set(distances.values())))}
    receiving_filter = pickup_warehouse_filter(country_id=city.region.country_id)
    if carrier_codes_for_city(city):
        receiving_filter |= Q(warehouse__seller_branch__city__isnull=False) & ~Q(
            warehouse__seller_branch__city_id=city.pk
        )
    stocks = ProductStock.objects.available(quantity=quantity).filter(receiving_filter, warehouse_id__in=distances)
    return stocks.alias(
        warehouse_priority=Case(
            *(When(warehouse_id=pk, then=Value(priorities[value])) for pk, value in distances.items()),
            default=Value(0),
        )
    ).order_by('warehouse_priority', 'price', 'pk')


def with_city_offer(queryset, *, city, quantity=1):
    if city is None:
        return queryset
    offers = city_stocks(city=city, quantity=quantity).filter(product_id=OuterRef('pk'))
    return queryset.annotate(
        selected_stock_id=Subquery(offers.values('pk')[:1]),
        offer_price=Subquery(offers.values('price')[:1]),
    ).alias(has_city_offer=Exists(offers))


def attach_selected_offers(products, *, city, quantity=1):
    """Добавляет выбранные предложения и способы получения пакетно для страницы товаров"""

    if city is None:
        return products
    products = list(products)
    stock_ids = {product.selected_stock_id for product in products if product.selected_stock_id is not None}
    stocks = list(
        ProductStock.objects.available(quantity=quantity)
        .filter(pk__in=stock_ids)
        .annotate(
            distance=Distance(
                Coalesce('warehouse__seller_branch__city__location', 'warehouse__location'), city.location
            ),
        )
        .select_related(
            'product',
            'warehouse__seller_branch__city__region',
        )
    )
    offers = stock_offers(stocks, city=city)
    for product in products:
        offer = offers.get(product.selected_stock_id)
        product.offer_price = offer['price'] if offer else None
        product.selected_offer = offer
    return products


def carrier_codes_for_city(city):
    return set(
        CarrierPickupPoint.objects.filter(
            city_id=city.pk,
            is_active=True,
            is_handout=True,
            location__isnull=False,
            carrier_code__in=('cdek', 'dellin'),
        ).values_list('carrier_code', flat=True)
    )


def stock_offers(stocks, *, city, points=None):
    """Собирает данные остатка и способов получения для каталога и списка складов"""
    stocks = list(stocks)
    if points is None:
        points = pickup_points_by_stock(stocks, destination=city.location, country_id=city.region.country_id)
    carrier_codes = carrier_codes_for_city(city)
    offers = {}
    for stock in stocks:
        origin = stock.warehouse.seller_branch.city if stock.warehouse.seller_branch_id else None
        offers[stock.pk] = {
            'stock_item_id': stock.pk,
            'warehouse_id': stock.warehouse_id,
            'city': origin,
            'is_local': origin.pk == city.pk if origin else False,
            'price': stock.price,
            'old_price': stock.old_price,
            'available_qty': stock.available_qty,
            'receiving_methods': [],
        }
        local_stores = [p for p in points[stock.pk]['stores'] if p.seller_branch.city_id == city.pk]
        local_points = [p for p in points[stock.pk]['network_pickup_points'] if p.city_id == city.pk]
        if any(is_direct_pickup(stock, p) for p in local_stores):
            offers[stock.pk]['receiving_methods'].append('pickup_point')
        if local_points or any(not is_direct_pickup(stock, p) for p in local_stores):
            offers[stock.pk]['receiving_methods'].append('network_pickup_point')
        if origin and origin.pk != city.pk:
            offers[stock.pk]['receiving_methods'].extend(code for code in ('cdek', 'dellin') if code in carrier_codes)
        choices = [(point, point.seller_branch.city, 'pickup_point') for point in points[stock.pk]['stores']]
        choices += [(point, point.city, 'network_pickup_point') for point in points[stock.pk]['network_pickup_points']]
        if not choices:
            if offers[stock.pk]['receiving_methods']:
                distance = getattr(stock, 'distance', getattr(stock, 'city_distance', None))
                offers[stock.pk].update(
                    receiving_city=city,
                    distance_km=round(distance.km, 1) if distance is not None else None,
                    store_id=None,
                    network_pickup_point_id=None,
                    requires_transfer=False,
                )
            else:
                offers.pop(stock.pk)
            continue
        point, receiving_city, method = min(
            choices,
            key=lambda item: (
                item[1].pk != city.pk,
                item[0].distance.m if item[0].distance else 0,
                0 if item[2] == 'pickup_point' else 1,
                item[0].pk,
            ),
        )
        offers[stock.pk].update(
            receiving_city=receiving_city,
            store_id=point.pk if method == 'pickup_point' else None,
            network_pickup_point_id=point.pk if method == 'network_pickup_point' else None,
            requires_transfer=method != 'pickup_point' or not is_direct_pickup(stock, point),
        )
        distance = getattr(stock, 'distance', getattr(stock, 'city_distance', None))
        offers[stock.pk]['distance_km'] = round(distance.km, 1) if distance is not None else None
    return offers
