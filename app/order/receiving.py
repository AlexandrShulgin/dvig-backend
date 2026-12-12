"""Доступность самовывоза для конкретных складских предложений"""

from django.db.models import Q
from django.core.exceptions import ValidationError
from django.contrib.gis.db.models.functions import Distance

from pickup.models import PickupPoint
from seller.models import Store, WarehouseStoreRoute, WarehouseTypeChoices, WarehouseDeliverySchedule


def is_direct_pickup(stock, store):
    return stock.warehouse.warehouse_type == WarehouseTypeChoices.OWN and store.warehouse_id == stock.warehouse_id


def validate_carrier_destination(point, *, city, carrier_code):
    """Проверяет выбранный пункт независимо от наличия рассчитанного срока перевозки"""
    if carrier_code not in ('cdek', 'dellin'):
        raise ValidationError('Выберите СДЭК или Деловые Линии')
    if not point.is_active or not point.is_handout or point.location is None:
        raise ValidationError('ПВЗ недоступен для получения')
    if not point.city_id or not point.city.is_active:
        raise ValidationError('ПВЗ не привязан к доступному городу')
    if point.carrier_code != carrier_code or point.city_id != city.pk:
        raise ValidationError('Перевозчик и город ПВЗ должны совпадать с заказом')


def pickup_warehouse_filter(*, country_id):
    """Собирает доступные пары продавец/склад один раз, независимо от числа товаров"""

    pairs = set(
        active_stores()
        .filter(seller_branch__city__region__country_id=country_id)
        .exclude(warehouse_id=None)
        .values_list('seller_branch__seller_id', 'warehouse_id')
    )
    pairs.update(
        active_store_routes()
        .filter(store__seller_branch__city__region__country_id=country_id)
        .values_list('store__seller_branch__seller_id', 'warehouse_id')
    )
    by_seller = {}
    for seller_id, warehouse_id in pairs:
        by_seller.setdefault(seller_id, set()).add(warehouse_id)
    shared_warehouses = list(
        active_pickup_schedules()
        .filter(pickup_point__city__region__country_id=country_id)
        .values_list('warehouse_id', flat=True)
        .distinct()
    )
    condition = Q(warehouse_id__in=shared_warehouses)
    for seller_id, warehouse_ids in by_seller.items():
        condition |= Q(product__seller_id=seller_id, warehouse_id__in=warehouse_ids)
    return condition


def active_stores():
    return Store.objects.filter(
        is_active=True,
        seller_branch__is_active=True,
        seller_branch__seller__is_active=True,
        seller_branch__city__is_active=True,
    )


def active_store_routes():
    return WarehouseStoreRoute.objects.filter(is_active=True, store__in=active_stores())


def active_pickup_schedules():
    return WarehouseDeliverySchedule.objects.filter(
        is_active=True, pickup_point__is_active=True, pickup_point__city__is_active=True
    )


def pickup_points_by_stock(stocks, *, city_id=None, destination=None, country_id=None):
    """Загружает точки для всех предложений четырьмя запросами без N+1"""

    stocks = list(stocks)
    warehouse_ids = {stock.warehouse_id for stock in stocks}
    seller_ids = {stock.product.seller_id for stock in stocks}
    if not stocks:
        return {}
    routes = active_store_routes().filter(
        warehouse_id__in=warehouse_ids, store__seller_branch__seller_id__in=seller_ids
    )
    stores = (
        active_stores()
        .filter(seller_branch__seller_id__in=seller_ids)
        .filter(
            Q(warehouse_id__in=warehouse_ids) | Q(pk__in=routes.values('store_id')),
        )
    )
    schedules = active_pickup_schedules().filter(warehouse_id__in=warehouse_ids)
    points = PickupPoint.objects.filter(pk__in=schedules.values('pickup_point_id'))
    if country_id is not None:
        stores = stores.filter(seller_branch__city__region__country_id=country_id)
        points = points.filter(city__region__country_id=country_id)
    if city_id is not None:
        stores = stores.filter(seller_branch__city_id=city_id)
        points = points.filter(city_id=city_id)
    if destination is not None:
        stores = stores.annotate(distance=Distance('seller_branch__city__location', destination))
        points = points.annotate(distance=Distance('city__location', destination))
    stores = list(stores.select_related('seller_branch__city__region').prefetch_related('working_hours').order_by('pk'))
    points = list(
        points.select_related('city__region__country', 'point_type').prefetch_related('working_hours').order_by('pk')
    )
    store_map = {store.pk: store for store in stores}
    point_map = {point.pk: point for point in points}
    stores_by_warehouse = {pk: set() for pk in warehouse_ids}
    points_by_warehouse = {pk: set() for pk in warehouse_ids}
    for store in stores:
        if store.warehouse_id in stores_by_warehouse:
            stores_by_warehouse[store.warehouse_id].add(store.pk)
    for warehouse_id, store_id in routes.values_list('warehouse_id', 'store_id'):
        if store_id in store_map:
            stores_by_warehouse[warehouse_id].add(store_id)
    for warehouse_id, point_id in schedules.values_list('warehouse_id', 'pickup_point_id'):
        if point_id in point_map:
            points_by_warehouse[warehouse_id].add(point_id)
    return {
        stock.pk: {
            'stores': [
                store_map[pk]
                for pk in sorted(stores_by_warehouse[stock.warehouse_id])
                if store_map[pk].seller_branch.seller_id == stock.product.seller_id
            ],
            'network_pickup_points': [point_map[pk] for pk in sorted(points_by_warehouse[stock.warehouse_id])],
        }
        for stock in stocks
    }


def common_pickup_points(stocks, *, city_id):
    """Выбирает точки, в которые можно получить все позиции выбранной корзины"""

    mapping = pickup_points_by_stock(stocks, city_id=city_id)
    result = {'stores': [], 'network_pickup_points': []}
    if not mapping:
        return result
    for key in result:
        common_ids = set.intersection(*({point.pk for point in entry[key]} for entry in mapping.values()))
        result[key] = [point for point in next(iter(mapping.values()))[key] if point.pk in common_ids]
    return result


def validate_pickup_destination(stocks, *, city, delivery_method, store=None, network_pickup_point=None):
    """Проверяет общий для API и оформления маршрут каждой позиции до выбранной точки"""

    if delivery_method not in ('pickup_point', 'network_pickup_point'):
        return
    points = common_pickup_points(stocks, city_id=city.pk)
    if delivery_method == 'pickup_point':
        if store is None or store.pk not in {point.pk for point in points['stores']}:
            raise ValidationError('Нельзя получить все выбранные товары в этом магазине')
    elif network_pickup_point is None or network_pickup_point.pk not in {
        point.pk for point in points['network_pickup_points']
    }:
        raise ValidationError('Нельзя доставить все выбранные товары в этот ПВЗ')
