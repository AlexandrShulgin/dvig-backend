import re
import math
import base64

from datetime import timedelta
from urllib.error import URLError, HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from django.conf import settings
from django.utils import timezone
from django.db.models import Count
from django.template.loader import render_to_string

from tenacity import retry, wait_exponential, retry_if_exception, stop_after_attempt

from geo.models import City
from order.models import DeliveryTypeChoices
from pickup.models import PickupPoint
from utils.browser import browser_page
from fulfillment.models import FulfillmentUnit


MAP_WIDTH = 920
MAP_HEIGHT = 960
MAX_ADDRESS_BADGES = 6


def _address_without_city(address: str, city_name: str) -> str:
    city_segment = re.compile(rf'^(?:(?:г(?:ород)?\.?)\s*)?{re.escape(city_name)}$', re.IGNORECASE)
    return ', '.join(
        part.strip() for part in address.split(',') if part.strip() and not city_segment.fullmatch(part.strip())
    )


def _project(latitude: float, longitude: float, zoom: int) -> tuple[float | int, float | int]:
    world_size = 256 * 2**zoom
    latitude = max(-85.0511, min(85.0511, latitude))
    sin_latitude = math.sin(math.radians(latitude))
    return (
        (longitude + 180) / 360 * world_size,
        (0.5 - math.log((1 + sin_latitude) / (1 - sin_latitude)) / (4 * math.pi)) * world_size,
    )


def _unproject(x: float, y: float, zoom: int) -> tuple[float | int, float | int]:
    world_size = 256 * 2**zoom
    return (
        math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / world_size)))),
        x / world_size * 360 - 180,
    )


def _get_map_view(points: list[tuple[float | int, float | int]]) -> tuple[int, tuple[float | int, float | int]]:
    projected = [_project(lat, lon, zoom=0) for lat, lon in points]
    min_x, max_x = min(point[0] for point in projected), max(point[0] for point in projected)
    min_y, max_y = min(point[1] for point in projected), max(point[1] for point in projected)
    span_x, span_y = max(max_x - min_x, 0.002), max(max_y - min_y, 0.002)
    zoom = max(1, min(18, math.floor(math.log2(min(790 / span_x, 800 / span_y)))))
    center = _unproject((min_x + max_x) / 2 * 2**zoom, (min_y + max_y) / 2 * 2**zoom, zoom)
    return zoom, center


def _fetch_map(url: str, provider_name: str) -> bytes:
    try:
        with urlopen(url, timeout=25) as response:
            if not response.headers.get('Content-Type', '').startswith('image/'):
                raise RuntimeError(f'{provider_name}: сервис не вернул изображение карты')
            return response.read()
    except (HTTPError, URLError, TimeoutError) as error:
        reason = f'HTTP {error.code}' if isinstance(error, HTTPError) else str(error)
        raise RuntimeError(f'{provider_name}: не удалось получить карту ({reason})') from error


def _get_geoapify_map(
    zoom: int,
    center: tuple[float | int, float | int],
    coordinates: list[tuple[float | int, float | int]],
) -> bytes:
    api_key = settings.GEOAPIFY_MAPS_API_KEY
    if not api_key:
        raise RuntimeError('Задайте GEOAPIFY_MAPS_API_KEY в настройках проекта')
    query = urlencode(
        {
            'style': 'osm-bright-smooth',
            'width': MAP_WIDTH,
            'height': MAP_HEIGHT,
            'center': f'lonlat:{center[1]:.6f},{center[0]:.6f}',
            'zoom': zoom,
            'lang': 'ru',
            'apiKey': api_key,
            'marker': '|'.join(
                f'lonlat:{longitude:.6f},{latitude:.6f};type:circle;color:#00be6c;size:32;'
                'icon:store;icontype:material;contentcolor:#121416;strokecolor:#ffffff;whitecircle:no'
                for latitude, longitude in coordinates
            ),
        }
    )
    return _fetch_map(url=f'https://maps.geoapify.com/v1/staticmap?{query}', provider_name='Geoapify')


@retry(
    retry=retry_if_exception(
        lambda error: (
            isinstance(error, RuntimeError)
            and isinstance(error.__cause__, (URLError, TimeoutError))
            and not isinstance(error.__cause__, HTTPError)
        )
    ),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=4),
    reraise=True,
)
def _get_2gis_map(
    zoom: int,
    center: tuple[float | int, float | int],
    coordinates: list[tuple[float | int, float | int]],
) -> bytes:
    api_key = settings.GIS2_MAPS_API_KEY
    if not api_key:
        raise RuntimeError('Задайте GIS2_MAPS_API_KEY в настройках проекта')
    marker = base64.b64encode((settings.BASE_DIR / 'staticfiles/img/pickup_point_marker.svg').read_bytes()).decode()
    points = '~'.join(f'{latitude:.6f},{longitude:.6f}' for latitude, longitude in coordinates)
    query = urlencode(
        {
            's': f'{MAP_WIDTH}x{MAP_HEIGHT}',
            'c': f'{center[0]:.6f},{center[1]:.6f}',
            'z': zoom,
            'key': api_key,
            'pt': f'{points}~b:{marker}~a:0.5,1',
        }
    )
    return _fetch_map(url=f'https://static.maps.2gis.com/2.0?{query}', provider_name='2ГИС Static API')


def _render_pickup_points_slide(city_id: int, provider: str) -> bytes:
    city = City.objects.get(pk=city_id)
    points = list(
        PickupPoint.objects.filter(city_id=city_id, is_active=True, location__isnull=False)
        .exclude(name__startswith='Тестовый')
        .prefetch_related('working_hours')
        .order_by('name')
    )
    if not points:
        raise ValueError(f'В городе «{city.name}» нет активных ПВЗ с координатами')

    now = timezone.now()
    orders_by_point = dict(
        FulfillmentUnit.objects.filter(
            network_pickup_point_id__in=[point.pk for point in points],
            delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            is_active=True,
            issued_at__gte=now - timedelta(days=30),
            issued_at__lt=now,
        )
        .values('network_pickup_point_id')
        .annotate(order_count=Count('order_id', distinct=True))
        .values_list('network_pickup_point_id', 'order_count')
    )
    points.sort(key=lambda point: (-orders_by_point.get(point.pk, 0), point.name.casefold()))

    coordinates = [(point.location.y, point.location.x) for point in points]
    zoom, center = _get_map_view(coordinates)
    if zoom > city.map_zoom:
        city_center = (city.location.y, city.location.x)
        zoom, center = _get_map_view([*coordinates, city_center])
        zoom = min(zoom, city.map_zoom)
    map_image = (
        _get_geoapify_map(zoom, center, coordinates)
        if provider == 'geoapify'
        else _get_2gis_map(zoom, center, coordinates)
    )
    works_daily = False
    for point in points:
        hours = {row.weekday: row for row in point.working_hours.all()}
        works_daily |= all(
            day in hours and not hours[day].is_closed and hours[day].opens_at and hours[day].closes_at
            for day in range(1, 8)
        )

    logo = (settings.BASE_DIR / 'staticfiles/img/logo_black_green.svg').read_bytes()
    addresses = [
        {'number': number, 'text': address}
        for number, point in enumerate(points, start=1)
        if (address := _address_without_city(point.address or '', city.name))
    ]
    html = render_to_string(
        template_name='services/slides/pickup_points.html',
        context={
            'city_name': city.name,
            'points_count': len(points),
            'addresses': addresses[:MAX_ADDRESS_BADGES],
            'addresses_extra_count': max(0, len(addresses) - MAX_ADDRESS_BADGES),
            'works_daily': works_daily,
            'map_data_uri': 'data:image/png;base64,' + base64.b64encode(map_image).decode(),
            'logo_data_uri': 'data:image/svg+xml;base64,' + base64.b64encode(logo).decode(),
        },
    )
    with browser_page(timeout=60_000) as page:
        page.set_content(html, wait_until='load')
        return page.screenshot(type='png', full_page=True)


def generate_pickup_points_slide(city_id: int, provider: str = 'geoapify') -> bytes:
    """Создает PNG-слайд с ПВЗ города через выбранный картографический сервис"""
    if provider not in {'geoapify', '2gis'}:
        raise ValueError('provider должен быть geoapify или 2gis')
    return _render_pickup_points_slide(city_id, provider)


def generate_pickup_points_slide_geoapify(city_id: int) -> bytes:
    """Создает PNG-слайд с картой Geoapify"""
    return generate_pickup_points_slide(city_id=city_id, provider='geoapify')


def generate_pickup_points_slide_2gis(city_id: int) -> bytes:
    """Создает PNG-слайд с картой 2ГИС"""
    return generate_pickup_points_slide(city_id=city_id, provider='2gis')
