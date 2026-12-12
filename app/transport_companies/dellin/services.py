from math import isfinite
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone
from django.contrib.gis.geos import Point
from django.contrib.gis.measure import D
from django.contrib.gis.db.models.functions import Distance

from httpx import get, post
from constance import config


DELLIN_ORDER_STATUSES_URL = 'https://api.dellin.ru/v3/orders/statuses.json'
DELLIN_TERMINALS_URL = 'https://api.dellin.ru/v3/public/terminals.json'


def _coordinates(data):
    try:
        longitude, latitude = float(data['longitude']), float(data['latitude'])
    except KeyError, TypeError, ValueError:
        return None
    if not (isfinite(longitude) and isfinite(latitude) and -180 <= longitude <= 180 and -90 <= latitude <= 90):
        return None
    return Point(longitude, latitude, srid=4326)


def _terminal_point(terminal, city_id, now):
    """Преобразует терминал без подмены фактического адреса юридическим"""
    from transport_companies.common.models import CarrierPickupPoint

    return CarrierPickupPoint(
        carrier_code='dellin',
        external_code=str(terminal['id']),
        city_id=city_id,
        name=terminal['name'],
        address=terminal['address'],
        location=_coordinates(terminal),
        point_type='TERMINAL',
        work_time=(terminal.get('calcSchedule', {}).get('arrival') or '')[:255],
        work_time_list=terminal.get('worktables', {}).get('worktable', []),
        work_time_exceptions=[
            {'description': value}
            for value in terminal.get('worktables', {}).get('specialWorktable', {}).get('giveout', [])
        ],
        phones=terminal.get('phones', []),
        is_handout=terminal.get('giveoutCargo') is True and terminal.get('isOffice') is not True,
        is_reception=terminal.get('receiveCargo') is True,
        weight_max=terminal.get('maxWeight') or None,
        last_seen_at=now,
    )


def sync_dellin_pickup_points(*, appkey=None):
    """Атомарно обновляет полный справочник и выключает исчезнувшие терминалы только после успешной загрузки"""
    from geo.models import City
    from transport_companies.common.models import CarrierPickupPoint
    from transport_companies.common.services import _upsert_points

    appkey = appkey or config.DELLIN_APPKEY
    if not appkey:
        raise ValueError('DELLIN_APPKEY не задан в Constance')
    response = post(DELLIN_TERMINALS_URL, json={'appkey': appkey}, timeout=30)
    response.raise_for_status()
    reference = response.json()
    url = urlsplit(reference['url'])
    if url.scheme not in ('http', 'https') or url.hostname != 'api.dellin.ru' or url.port not in (None, 443):
        raise ValueError('Некорректный адрес справочника Деловых Линий')
    response = get(url._replace(scheme='https').geturl(), timeout=60)
    response.raise_for_status()
    cities = response.json()['city']
    if not isinstance(cities, list) or not cities:
        raise ValueError('Пустой или некорректный справочник Деловых Линий')
    now = timezone.now()
    points = []
    codes = set()
    for city in cities:
        location = _coordinates(city)
        # Название и близость исключают привязку к одноимённому городу другого региона
        matched_city = (
            City.objects.filter(name__iexact=city['name'], is_active=True, location__distance_lte=(location, D(km=50)))
            .annotate(distance=Distance('location', location))
            .order_by('distance', 'pk')
            .first()
            if location
            else None
        )
        terminals = city['terminals']['terminal']
        if not isinstance(terminals, list):
            raise ValueError('Некорректный список терминалов')
        for terminal in terminals:
            point = _terminal_point(terminal, matched_city.pk if matched_city else None, now)
            if not point.external_code or point.external_code in codes:
                raise ValueError('Пустой или повторный код терминала')
            codes.add(point.external_code)
            points.append(point)
    if not points:
        raise ValueError('В справочнике нет терминалов')
    with transaction.atomic():
        for offset in range(0, len(points), 500):
            _upsert_points(points[offset : offset + 500])
        deactivated = (
            CarrierPickupPoint.objects.filter(carrier_code='dellin', is_active=True)
            .exclude(external_code__in=codes)
            .update(is_active=False)
        )
    return {
        'published': len(points),
        'unmatched_points': sum(point.city_id is None for point in points),
        'deactivated': deactivated,
    }


def get_dellin_order_statuses(tracking_number: str) -> dict:
    """Получает подробные статусы заказа «Деловых линий»"""

    appkey = config.DELLIN_APPKEY
    if not appkey:
        raise ValueError('DELLIN_APPKEY не задан в Constance')
    response = post(
        DELLIN_ORDER_STATUSES_URL,
        json={'appkey': appkey, 'orderID': tracking_number, 'category': ['EXECUTIONS']},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    metadata = data.get('metadata') if isinstance(data, dict) else None
    if not isinstance(metadata, dict) or metadata.get('status') != 200:
        raise ValueError('«Деловые линии» вернули некорректный ответ')
    statuses = data.get('statuses')
    if not isinstance(statuses, list) or any(not isinstance(status, dict) for status in statuses):
        raise ValueError('«Деловые линии» вернули некорректный список статусов')
    return data
