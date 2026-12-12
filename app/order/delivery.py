"""Предварительные сроки для явно выбранных складских предложений"""

from math import ceil
from datetime import time, datetime, timedelta

from django.utils import timezone

from seller.models import WarehouseStoreRoute, WarehouseDeliverySchedule


def pickup_estimates(stocks, *, city, points, now=None):
    """Считает сроки точек и самый ранний известный срок каждой локальной плитки"""
    from .receiving import is_direct_pickup

    now = now or timezone.now()
    result = {'stores': {}, 'network_pickup_points': {}, 'methods': {}}
    candidates = {'pickup_point': [], 'network_pickup_point': []}
    for kind, method in (('stores', 'pickup_point'), ('network_pickup_points', 'network_pickup_point')):
        for point in points[kind]:
            estimate = estimate_delivery(
                stocks,
                city=city,
                delivery_method=method,
                now=now,
                store=point if kind == 'stores' else None,
                network_pickup_point=point if kind == 'network_pickup_points' else None,
            )
            ready = datetime.fromisoformat(estimate['estimate_min']) if estimate['estimate_min'] else None
            minutes = max(0, ceil((ready - now).total_seconds() / 60)) if ready else None
            details = {
                'ready_at': ready,
                'delivery_minutes': minutes,
                'delivery_time': f'от {minutes} мин.' if minutes is not None else None,
            }
            result[kind][point.pk] = details
            tile = (
                'pickup_point'
                if kind == 'stores' and all(is_direct_pickup(s, point) for s in stocks)
                else 'network_pickup_point'
            )
            if ready:
                candidates[tile].append(details)
    for method, values in candidates.items():
        if values:
            result['methods'][method] = min(values, key=lambda value: value['ready_at'])
    return result


def add_working_minutes(start, minutes, *, hours, tz, exceptions=None):
    """Прибавляет рабочие минуты с учётом часового пояса и исключений календаря"""
    cursor = start.astimezone(tz)
    weekly = {entry.weekday: entry for entry in hours}
    for _ in range(370):
        day = cursor.date()
        exception = (exceptions or {}).get(day.isoformat(), 'weekly')
        entry = weekly.get(day.isoweekday())
        if exception == 'weekly':
            window = (entry.opens_at, entry.closes_at) if entry and not entry.is_closed else None
        else:
            try:
                window = tuple(time.fromisoformat(value) for value in exception) if exception else None
            except TypeError, ValueError:
                return None
        if window and len(window) == 2 and all(window) and window[0] < window[1]:
            opens, closes = (datetime.combine(day, value, tzinfo=tz) for value in window)
            cursor = max(cursor, opens)
            available = max((closes - cursor).total_seconds() / 60, 0)
            if available > 0 and minutes <= available:
                return cursor + timedelta(minutes=minutes)
            minutes -= available
        cursor = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return None


def scheduled_arrival(warehouse, point, ready):
    """Находит ближайшее окно прибытия из склада в собственный сетевой ПВЗ"""
    from fulfillment.services import _find_delivery_candidates

    tz = point.city.get_timezone() or timezone.get_default_timezone()
    local_ready = ready.astimezone(tz)
    schedules = list(WarehouseDeliverySchedule.objects.filter(warehouse=warehouse, pickup_point=point, is_active=True))

    def make_dt(day, at):
        return datetime.combine(day, at, tzinfo=tz)

    def next_weekday(day, weekday):
        return day + timedelta(days=(weekday - day.isoweekday()) % 7)

    candidates = _find_delivery_candidates(schedules, local_ready, make_dt, next_weekday)
    return min(candidates) if candidates else None


def _arrival_at_destination(warehouse, ready, store, network_pickup_point, carrier_origin_id, origin_city):
    """Добавляет маршрут до выбранной точки получения или консолидации"""
    arrival = None
    if store:
        if store.warehouse_id == warehouse.pk:
            arrival = ready
        else:
            route = WarehouseStoreRoute.objects.filter(warehouse=warehouse, store=store, is_active=True).first()
            if route:
                arrival = ready + timedelta(minutes=route.transit_minutes)
        if arrival:
            arrival = add_working_minutes(
                arrival,
                0,
                hours=list(store.working_hours.all()),
                tz=store.seller_branch.city.get_timezone() or timezone.get_default_timezone(),
            )
    elif network_pickup_point:
        arrival = scheduled_arrival(warehouse, network_pickup_point, ready)
    elif origin_city and carrier_origin_id == origin_city.pk:
        arrival = ready
    return arrival


def _carrier_origin_id(carrier_code, network_pickup_point):
    """Определяет город отгрузки из тех же настроек, что и накладная перевозчика"""
    if carrier_code == 'cdek':
        from transport_companies.cdek.models import CDEKCity
        from transport_companies.cdek.services import _get_sender_city_code
        from transport_companies.cdek.exceptions import CDEKError

        try:
            code = _get_sender_city_code(network_pickup_point=network_pickup_point)
        except CDEKError, ValueError, TypeError:
            return None
        return CDEKCity.objects.filter(cdek_code=code).values_list('city_id', flat=True).first()
    return network_pickup_point.city_id if network_pickup_point else None


def estimate_delivery(
    stocks, *, city, delivery_method, store=None, network_pickup_point=None, now=None, carrier_code=None
):
    """Оценивает получение всех выбранных позиций без подмены неизвестного маршрута"""
    now = now or timezone.now()
    arrivals = []
    missing = []
    carrier = delivery_method in ('transport_company', 'city_courier')
    carrier_origin_id = _carrier_origin_id(carrier_code, network_pickup_point) if carrier else None
    if carrier and not carrier_origin_id:
        missing.append('carrier:origin')
    for stock in stocks:
        warehouse = stock.warehouse
        origin_city = warehouse.seller_branch.city if warehouse.seller_branch_id else None
        tz = origin_city.get_timezone() if origin_city else city.get_timezone()
        if warehouse.preparation_minutes is None:
            missing.append(f'warehouse:{warehouse.pk}:preparation')
            continue
        ready = add_working_minutes(
            now,
            warehouse.preparation_minutes,
            hours=list(warehouse.working_hours.all()),
            tz=tz or timezone.get_default_timezone(),
            exceptions=warehouse.calendar_exceptions,
        )
        if ready is None:
            missing.append(f'warehouse:{warehouse.pk}:calendar')
            continue
        arrival = _arrival_at_destination(warehouse, ready, store, network_pickup_point, carrier_origin_id, origin_city)
        if arrival:
            arrivals.append(arrival)
        else:
            missing.append(f'warehouse:{warehouse.pk}:route')
    ready_at = max(arrivals) if arrivals and not missing else None
    if ready_at and network_pickup_point:
        if network_pickup_point.assembly_minutes is None:
            missing.append('pickup_point:assembly')
            ready_at = None
        else:
            ready_at = add_working_minutes(
                ready_at,
                network_pickup_point.assembly_minutes,
                hours=list(network_pickup_point.working_hours.all()),
                tz=network_pickup_point.city.get_timezone() or timezone.get_default_timezone(),
            )
            if ready_at is None:
                missing.append('pickup_point:calendar')
    estimate_min = estimate_max = ready_at
    if carrier:
        from transport_companies.common.models import DeliveryRoute

        route = (
            DeliveryRoute.objects.filter(
                carrier_code=carrier_code,
                from_city_id=carrier_origin_id,
                to_city=city,
                is_active=True,
            ).first()
            if carrier_origin_id
            else None
        )
        if route and ready_at:
            dispatch = ready_at + timedelta(minutes=route.handoff_minutes)
            estimate_min = dispatch + timedelta(days=route.period_min_days)
            estimate_max = dispatch + timedelta(days=route.period_max_days)
        else:
            estimate_min = estimate_max = None
            missing.append('carrier:route')
    return {
        'ready_at': ready_at.isoformat() if ready_at else None,
        'estimate_min': estimate_min.isoformat() if estimate_min else None,
        'estimate_max': estimate_max.isoformat() if estimate_max else None,
        'is_estimate': True,
        'missing_reasons': sorted(set(missing)),
    }
