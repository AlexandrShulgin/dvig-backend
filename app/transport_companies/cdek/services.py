"""Сервисный слой CDEK-интеграции.

Все вызовы CDEK API — только здесь:

- `get_cdek_client` — инициализация клиента с учётными данными из constance;
- `calculate_cdek_delivery` — расчёт стоимости/сроков по коду города;
- `create_cdek_order` — создание накладной по заказу, сохранение трек-номера;
- `get_cdek_order_info` — трекинг статуса отправления;
- `sync_cdek_pickup_points` — синхронизация ПВЗ для заданного города.

Паттерн: вызов API вне транзакции → сохранение результата в БД.
Все ошибки API оборачиваются в CDEKError.
"""

import logging

from collections import defaultdict

from django.db import transaction
from django.conf import settings
from django.utils import timezone
from django.db.models import Q
from django.contrib.gis.geos import Point

from cdek.client import CdekClient


try:
    from cdek.exceptions import CDEKException
except ImportError:  # cdek > 1.1.12 переименовал исключение без обратной совместимости
    from cdek.exceptions import CdekException as CDEKException

from transport_companies.cdek.exceptions import CDEKError


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Клиент
# ---------------------------------------------------------------------------


def get_cdek_client() -> CdekClient:
    """Возвращает инициализированный клиент CDEK API.

    Читает CDEK_ACCOUNT и CDEK_PASSWORD из constance.
    Если аккаунт = 'TEST' — библиотека автоматически переключается на тестовый контур.

    Raises:
        CDEKError: если учётные данные не заданы в constance.
    """
    from constance import config

    account: str = config.CDEK_ACCOUNT
    password: str = config.CDEK_PASSWORD

    if not account:
        raise CDEKError('CDEK_ACCOUNT не задан в настройках (Constance)')

    client: CdekClient = CdekClient(account=account, secure=password or None)

    try:
        client.tariff.all()
    except Exception as exc:
        raise exc
    else:
        return client


# ---------------------------------------------------------------------------
# Расчёт доставки
# ---------------------------------------------------------------------------


def calculate_cdek_delivery(
    *,
    from_cdek_code: int,
    to_cdek_code: int,
    weight_grams: int = 1000,
) -> list[dict]:
    """Расчёт стоимости и сроков доставки по всем доступным тарифам.

    Args:
        from_cdek_code: Код города отправления в CDEK.
        to_cdek_code: Код города получения в CDEK.
        weight_grams: Общий вес посылки в граммах.

    Returns:
        Список словарей с ключами: tariff_code, tariff_name,
        delivery_sum, period_min, period_max.

    Raises:
        CDEKError: при сбоях взаимодействия с API CDEK.
    """
    from cdek.apps.tariff.requests import TariffListRequest

    try:
        client = get_cdek_client()
        request = (
            TariffListRequest()
            .set_city_codes(from_location=from_cdek_code, to_location=to_cdek_code)
            .set_package_weight(weight_grams)
        )
        response = client.tariff.calc_list(request)
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при расчёте доставки: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при расчёте доставки CDEK: {exc}') from exc

    return [
        {
            'tariff_code': tariff.tariff_code,
            'tariff_name': tariff.tariff_name,
            'delivery_sum': tariff.delivery_sum,
            'period_min': tariff.period_min,
            'period_max': tariff.period_max,
        }
        for tariff in response.tariff_codes or []
    ]


# ---------------------------------------------------------------------------
# Создание накладной
# ---------------------------------------------------------------------------


def _get_sender_city_code(order=None, *, network_pickup_point=None) -> int:
    """Возвращает код города отправления из ПВЗ отгрузки или constance.

    Raises:
        CDEKError: если CDEK_SENDER_CITY_CODE не задан.
    """
    if order is not None and order.network_pickup_point_id:
        network_pickup_point = order.network_pickup_point
    if network_pickup_point is not None:
        from transport_companies.cdek.models import CDEKCity

        try:
            return CDEKCity.objects.get(city_id=network_pickup_point.city_id).cdek_code
        except CDEKCity.DoesNotExist:
            raise CDEKError(
                f'Для ПВЗ отгрузки «{network_pickup_point}» не задан код CDEK. Добавьте запись CDEKCity для города ПВЗ.'
            ) from None

    from constance import config

    code = getattr(config, 'CDEK_SENDER_CITY_CODE', None)
    if not code:
        raise CDEKError('CDEK_SENDER_CITY_CODE не задан в настройках (Constance)')
    return int(code)


def _get_recipient_city_code(order) -> int:
    """Возвращает CDEK-код города получателя из привязки CDEKCity → geo.City.

    Raises:
        CDEKError: если для города заказа нет маппинга CDEKCity.
    """
    from transport_companies.cdek.models import CDEKCity

    try:
        cdek_city = CDEKCity.objects.get(city_id=order.city_id)
    except CDEKCity.DoesNotExist:
        raise CDEKError(
            f'Для города «{order.city}» не задан код CDEK. Добавьте запись CDEKCity в разделе «Города CDEK».'
        ) from None
    return cdek_city.cdek_code


def create_cdek_order(order) -> str:
    """Создаёт отправление вне транзакции и запрещает повтор после неоднозначного ответа"""
    from django.db import connection

    from common.locks import redis_lock
    from order.models import Order

    if connection.in_atomic_block:
        raise CDEKError('Создание отправления нельзя выполнять внутри транзакции')
    with redis_lock(f'cdek:order:{order.pk}', timeout=120):
        order = Order.objects.get(pk=order.pk)
        if order.tracking_number:
            return order.tracking_number
        if order.carrier_order_uuid:
            Order.objects.filter(pk=order.pk).update(tracking_number=order.carrier_order_uuid)
            return order.carrier_order_uuid
        if order.carrier_request_started_at:
            raise CDEKError('Результат предыдущего запроса неизвестен; сверьте накладную в CDEK перед повтором')
        if order.status not in ('ready_to_ship', 'transferred_to_delivery'):
            raise CDEKError('Заказ не готов к отправке')
        return _create_cdek_order(order)


def _add_cdek_packages(order, cdek_order, places):
    """Добавляет реальные грузовые места и проверяет ограничения выбранного пункта"""
    from cdek.apps.models.package import Package

    for place in places:
        if order.carrier_pickup_point_id:
            point = order.carrier_pickup_point
            if not point.is_active or not point.is_handout:
                raise CDEKError('Выбранный ПВЗ больше не доступен')
            if (point.weight_min and place.weight_kg < point.weight_min) or (
                point.weight_max and place.weight_kg > point.weight_max
            ):
                raise CDEKError('Вес грузового места не соответствует ограничениям ПВЗ')
        cdek_order.add_package(
            Package(
                number=str(place.number),
                weight=int(place.weight_kg * 1000),
                length=place.length_cm,
                width=place.width_cm,
                height=place.height_cm,
            )
        )


@transaction.atomic
def _claim_cdek_request(order_id):
    """Фиксирует начало запроса под той же блокировкой, что и отмена заказа"""
    from order.models import Order

    current = Order.objects.select_for_update().get(pk=order_id)
    if current.status not in ('ready_to_ship', 'transferred_to_delivery'):
        raise CDEKError('Заказ не готов к отправке')
    if current.carrier_request_started_at or current.carrier_order_uuid or current.tracking_number:
        raise CDEKError('Создание отправления уже начато; сверьте накладную в CDEK')
    Order.objects.filter(pk=current.pk).update(carrier_request_started_at=timezone.now())


def _create_cdek_order(order) -> str:
    """Формирует накладную из подтверждённых параметров и сохраняет UUID сразу после ответа"""
    from constance import config
    from cdek.apps.models.contact import Contact
    from cdek.apps.order.requests import OrderRequest
    from cdek.apps.models.location import OrderLocation

    if not order.delivery_address and not order.carrier_pickup_point_id:
        raise CDEKError(f'У заказа #{order.number} не заполнено место получения')
    if not order.tariff_code or not order.delivery_quote_confirmed:
        raise CDEKError('Подтвердите стоимость получения и выберите тариф перевозчика')
    places = list(order.cargo_places.all())
    if not places:
        raise CDEKError('Укажите фактические грузовые места, вес и габариты')
    tariff_code = order.tariff_code
    sender_city_code = _get_sender_city_code(order)
    recipient_city_code = _get_recipient_city_code(order)

    # Данные отправителя из constance
    sender_name = getattr(config, 'CDEK_SENDER_NAME', None) or 'DVIG'
    sender_phone = getattr(config, 'CDEK_SENDER_PHONE', None)
    sender_address = getattr(config, 'CDEK_SENDER_ADDRESS', None) or ''
    if order.network_pickup_point_id:
        sender_address = order.network_pickup_point.address
    if not sender_address:
        raise CDEKError('Укажите адрес отправителя CDEK')

    # Данные получателя
    customer = order.customer
    recipient_name = order.recipient_name or customer.get_full_name()
    recipient_phone = order.recipient_phone or str(customer.phone or '')
    if not recipient_name or not recipient_phone:
        raise CDEKError('Укажите имя и телефон получателя')

    # Формируем запрос
    sender_contact = Contact(name=sender_name)
    if sender_phone:
        sender_contact.add_phone(sender_phone)

    recipient_contact = Contact(name=recipient_name)
    recipient_contact.add_phone(recipient_phone)

    from_location = OrderLocation(
        code=sender_city_code,
        address=sender_address,
    )
    to_location = (
        OrderLocation(code=recipient_city_code, address=order.delivery_address)
        if not order.carrier_pickup_point_id
        else None
    )
    cdek_order = OrderRequest(
        number=str(order.number),
        tariff_code=int(tariff_code),
        sender=sender_contact,
        recipient=recipient_contact,
        from_location=from_location,
        to_location=to_location,
        delivery_point=(
            order.delivery_destination_snapshot.get('external_code') or order.carrier_pickup_point.external_code
        )
        if order.carrier_pickup_point_id
        else None,
    )
    _add_cdek_packages(order, cdek_order, places)
    client = get_cdek_client()
    from order.models import Order

    _claim_cdek_request(order.pk)

    # Вызов API вне транзакции
    try:
        entity_response = client.order.create(cdek_order)
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при создании накладной: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при создании накладной CDEK: {exc}') from exc

    # Получаем UUID накладной из ответа и запрашиваем cdek_number
    order_uuid = entity_response.get_entry_uuid()
    if not order_uuid:
        raise CDEKError('CDEK API не вернул UUID созданной накладной')

    Order.objects.filter(pk=order.pk).update(carrier_order_uuid=str(order_uuid))
    tracking_number = str(order_uuid)  # UUID как fallback

    try:
        order_info = client.order.get_by_uuid(order_uuid)
        if order_info.entity and order_info.entity.cdek_number:
            tracking_number = str(order_info.entity.cdek_number)
    except Exception:
        logger.warning('Не удалось получить cdek_number для UUID=%s, используем UUID', order_uuid)

    old_tracking_number = (order.tracking_number or '').strip()

    # Сохраняем трек-номер
    with transaction.atomic():
        from order.models import Order

        Order.objects.filter(pk=order.pk).update(tracking_number=tracking_number)
        order.tracking_number = tracking_number

        if old_tracking_number != tracking_number.strip():
            from order.notifications import notify_pvz_managers_tracking_number_changed

            order_id = order.pk
            transaction.on_commit(lambda: notify_pvz_managers_tracking_number_changed(order_id))

    logger.info('CDEK накладная создана: заказ #%s → трек %s', order.number, tracking_number)
    return tracking_number


# ---------------------------------------------------------------------------
# Трекинг
# ---------------------------------------------------------------------------


def get_cdek_order_info(tracking_number: str) -> dict:
    """Получить информацию о статусе заказа CDEK по трек-номеру.

    Поддерживает как cdek_number (числовой), так и UUID (строка с дефисами).

    Returns:
        dict с ключами: status, status_name, status_datetime, planned_delivery_date, city.

    Raises:
        CDEKError: при сбоях API.
    """
    try:
        client = get_cdek_client()
        if '-' in tracking_number:
            response = client.order.get_by_uuid(tracking_number)
        else:
            response = client.order.get_by_cdek_number(tracking_number)
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при запросе статуса: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при запросе статуса CDEK: {exc}') from exc

    order = response.entity
    if order is None:
        raise CDEKError(f'CDEK не нашёл заказ с трек-номером {tracking_number}')

    latest_status = order.statuses[0] if order.statuses else None
    return {
        'status': latest_status.code if latest_status else None,
        'status_name': latest_status.name if latest_status else None,
        'status_datetime': latest_status.date_time.isoformat() if latest_status else None,
        'planned_delivery_date': (order.planned_delivery_date.isoformat() if order.planned_delivery_date else None),
        'city': latest_status.city if latest_status else None,
    }


# ---------------------------------------------------------------------------
# Синхронизация ПВЗ
# ---------------------------------------------------------------------------


CDEK_SYNC_PAGE_SIZE = 1000
CDEK_SYNC_MAX_PAGES = 1000


def _api_data(value) -> dict:
    """Преобразует модель ответа CDEK в JSON-safe словарь"""
    if isinstance(value, dict):
        return value
    return value.model_dump(mode='json', by_alias=True)


def _point(longitude, latitude) -> Point | None:
    """Создаёт GIS-точку, если API вернул обе координаты"""
    if longitude is None or latitude is None:
        return None
    return Point(x=float(longitude), y=float(latitude), srid=settings.SRID)


def _normalize_name(value: str | None) -> str:
    """Нормализует название для консервативного сопоставления справочников"""
    return ' '.join((value or '').casefold().replace('ё', 'е').replace('.', '').split())


def _region_key(country_code: str | None, region_code: int | None, region_name: str | None) -> tuple:
    """Возвращает стабильный ключ региона CDEK из ответа API"""
    country_code = (country_code or '').upper()
    if region_code is not None:
        return country_code, 'code', region_code
    return country_code, 'name', _normalize_name(region_name)


def sync_cdek_regions(
    *, country_codes: tuple[str, ...] | None = None, page_size: int = CDEK_SYNC_PAGE_SIZE
) -> dict[str, int]:
    """Обновляет страны и регионы CDEK, не изменяя ручные связи с geo"""
    from cdek.apps.location.filters import RegionFilter

    from transport_companies.cdek.models import CDEKRegion, CDEKCountry

    country_codes = country_codes or tuple(settings.CDEK_SYNC_COUNTRY_CODES)
    seen_at = timezone.now()
    payloads = []

    try:
        client = get_cdek_client()
        for page in range(CDEK_SYNC_MAX_PAGES):
            regions = client.location.regions(
                RegionFilter(country_codes=','.join(country_codes), size=page_size, page=page, lang='rus')
            )
            payloads.extend(_api_data(region) for region in regions)
            if len(regions) < page_size:
                break
        else:
            raise CDEKError('CDEK API превысил допустимое число страниц регионов')
    except CDEKError:
        raise
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при загрузке регионов: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при загрузке регионов CDEK: {exc}') from exc

    active_regions = CDEKRegion.objects.filter(country__code__in=country_codes, is_active=True)
    if not payloads and active_regions.exists():
        raise CDEKError('CDEK API вернул пустой справочник регионов; деактивация отменена')

    countries = {}
    for data in payloads:
        code = (data.get('country_code') or '').upper()
        if not code:
            continue
        country, _ = CDEKCountry.objects.update_or_create(
            code=code,
            defaults={
                'name': data.get('country') or code,
                'last_seen_at': seen_at,
                'raw_data': {'country_code': code, 'country': data.get('country') or ''},
                'is_active': True,
            },
        )
        countries[code] = country

    synced_regions = 0
    for data in payloads:
        country = countries.get((data.get('country_code') or '').upper())
        name = data.get('region') or ''
        if country is None or not name:
            continue
        cdek_code = data.get('region_code')
        region = None
        if cdek_code is not None:
            region = CDEKRegion.objects.filter(country=country, cdek_code=cdek_code).first()
        if region is None:
            region = CDEKRegion.objects.filter(country=country, name=name).first()
        if region is None:
            region = CDEKRegion(country=country)
        region.cdek_code = cdek_code
        region.name = name
        region.kladr_region_code = data.get('kladr_region_code') or ''
        region.last_seen_at = seen_at
        region.raw_data = data
        region.is_active = True
        region.save()
        synced_regions += 1

    CDEKCountry.objects.filter(code__in=country_codes, is_active=True).filter(
        Q(last_seen_at__lt=seen_at) | Q(last_seen_at__isnull=True)
    ).update(is_active=False)
    active_regions.filter(Q(last_seen_at__lt=seen_at) | Q(last_seen_at__isnull=True)).update(is_active=False)
    logger.info('CDEK страны и регионы синхронизированы: %s / %s', len(countries), synced_regions)
    return {'countries': len(countries), 'regions': synced_regions}


def _bulk_upsert_cities(payloads: list[dict], seen_at) -> int:
    """Сохраняет страницу городов без изменения ручных связей с geo.City"""
    from transport_companies.cdek.models import CDEKCity, CDEKRegion

    region_map = {}
    for region in CDEKRegion.objects.filter(is_active=True).select_related('country'):
        region_map[_region_key(region.country.code, region.cdek_code, region.name)] = region
        region_map[_region_key(region.country.code, None, region.name)] = region

    now = timezone.now()
    cities = [
        CDEKCity(
            cdek_code=data['code'],
            cdek_uuid=data.get('city_uuid'),
            cdek_name=data.get('city') or str(data['code']),
            region=region_map.get(_region_key(data.get('country_code'), data.get('region_code'), data.get('region'))),
            cdek_sub_region=data.get('sub_region') or '',
            fias_guid=data.get('fias_guid'),
            location=_point(data.get('longitude'), data.get('latitude')),
            time_zone=data.get('time_zone') or '',
            payment_limit=data.get('payment_limit'),
            last_seen_at=seen_at,
            raw_data=data,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        for data in payloads
    ]
    if not cities:
        return 0

    CDEKCity.objects.bulk_create(
        cities,
        batch_size=CDEK_SYNC_PAGE_SIZE,
        update_conflicts=True,
        unique_fields=('cdek_code',),
        update_fields=(
            'cdek_uuid',
            'cdek_name',
            'region',
            'cdek_sub_region',
            'fias_guid',
            'location',
            'time_zone',
            'payment_limit',
            'last_seen_at',
            'raw_data',
            'is_active',
            'updated_at',
        ),
    )
    return len(cities)


def sync_cdek_cities(*, country_codes: tuple[str, ...] | None = None, page_size: int = CDEK_SYNC_PAGE_SIZE) -> int:
    """Постранично обновляет населённые пункты CDEK и деактивирует пропавшие"""
    from cdek.apps.location.filters import CityListFilter

    from transport_companies.cdek.models import CDEKCity

    country_codes = country_codes or tuple(settings.CDEK_SYNC_COUNTRY_CODES)
    seen_at = timezone.now()
    synced = 0

    try:
        client = get_cdek_client()
        for page in range(CDEK_SYNC_MAX_PAGES):
            cities = client.location.cities(
                CityListFilter(country_codes=','.join(country_codes), size=page_size, page=page, lang='rus')
            )
            payloads = [_api_data(city) for city in cities]
            synced += _bulk_upsert_cities(payloads, seen_at)
            if len(cities) < page_size:
                break
        else:
            raise CDEKError('CDEK API превысил допустимое число страниц городов')
    except CDEKError:
        raise
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при загрузке городов: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при загрузке городов CDEK: {exc}') from exc

    active_cities = CDEKCity.objects.filter(region__country__code__in=country_codes, is_active=True)
    if synced == 0 and active_cities.exists():
        raise CDEKError('CDEK API вернул пустой справочник городов; деактивация отменена')

    active_cities.filter(Q(last_seen_at__lt=seen_at) | Q(last_seen_at__isnull=True)).update(is_active=False)
    logger.info('CDEK города синхронизированы: %s', synced)
    return synced


def link_cdek_geography() -> dict:
    """Консервативно связывает страны, регионы и города CDEK с нашей географией"""
    from geo.models import City, Region, Country
    from transport_companies.cdek.models import CDEKCity, CDEKRegion, CDEKCountry

    country_updates = []
    countries_by_code = {country.iso_code.upper(): country for country in Country.objects.all()}
    linked_country_ids = set(CDEKCountry.objects.exclude(country_id=None).values_list('country_id', flat=True))
    for cdek_country in CDEKCountry.objects.filter(country_id=None, is_active=True):
        country = countries_by_code.get(cdek_country.code.upper())
        if country is None or country.id in linked_country_ids:
            continue
        cdek_country.country = country
        country_updates.append(cdek_country)
        linked_country_ids.add(country.id)
    CDEKCountry.objects.bulk_update(country_updates, fields=('country',), batch_size=CDEK_SYNC_PAGE_SIZE)

    linked_region_ids = set(CDEKRegion.objects.exclude(region_id=None).values_list('region_id', flat=True))
    regions_by_name: dict[tuple[int, str], list] = defaultdict(list)
    for region in Region.objects.select_related('country'):
        regions_by_name[(region.country_id, _normalize_name(region.name))].append(region)
    region_updates = []
    cdek_regions = CDEKRegion.objects.filter(region_id=None, country__country_id__isnull=False, is_active=True)
    for cdek_region in cdek_regions.select_related('country'):
        candidates = regions_by_name.get((cdek_region.country.country_id, _normalize_name(cdek_region.name)), [])
        region = candidates[0] if len(candidates) == 1 else None
        if region is None or region.id in linked_region_ids:
            continue
        cdek_region.region = region
        region_updates.append(cdek_region)
        linked_region_ids.add(region.id)
    CDEKRegion.objects.bulk_update(region_updates, fields=('region',), batch_size=CDEK_SYNC_PAGE_SIZE)

    linked_city_ids = set(CDEKCity.objects.exclude(city_id=None).values_list('city_id', flat=True))
    available_cities = list(
        City.objects.exclude(id__in=linked_city_ids).select_related('region', 'region__country').order_by('id')
    )
    by_fias = {city.fias_id: city for city in available_cities if city.fias_id}
    by_name: dict[tuple[str, str, str], list] = defaultdict(list)
    for city in available_cities:
        by_name[
            (
                city.region.country.iso_code.upper(),
                _normalize_name(city.region.name),
                _normalize_name(city.name),
            )
        ].append(city)

    linked = {'fias': 0, 'name': 0}
    updates = []
    cities = CDEKCity.objects.filter(city_id=None, is_active=True).select_related('region', 'region__country')
    for cdek_city in cities.order_by('id'):
        city = by_fias.get(cdek_city.fias_guid)
        method = 'fias'
        if city is None:
            candidates = by_name.get(
                (
                    cdek_city.region.country.code.upper() if cdek_city.region_id else '',
                    _normalize_name(cdek_city.region.name if cdek_city.region_id else ''),
                    _normalize_name(cdek_city.cdek_name),
                ),
                [],
            )
            city = candidates[0] if len(candidates) == 1 else None
            method = 'name'
        if city is None or city.id in linked_city_ids:
            continue

        cdek_city.city = city
        updates.append(cdek_city)
        linked_city_ids.add(city.id)
        linked[method] += 1

    CDEKCity.objects.bulk_update(updates, fields=('city',), batch_size=CDEK_SYNC_PAGE_SIZE)
    result = {
        'countries': len(country_updates),
        'regions': len(region_updates),
        'cities': linked,
    }
    logger.info('CDEK география связана: %s', result)
    return result


def link_cdek_cities() -> dict[str, int]:
    """Обратная совместимость для ручных вызовов связывания городов"""
    return link_cdek_geography()['cities']


def _pickup_point_from_payload(data: dict, city, seen_at):
    """Строит запись ПВЗ из JSON-safe ответа CDEK"""
    from transport_companies.cdek.models import CDEKPickupPoint

    location = data.get('location') or {}
    phones = data.get('phones') or []
    first_phone = phones[0].get('number', '') if phones else ''
    now = timezone.now()
    return CDEKPickupPoint(
        code=data['code'],
        cdek_uuid=data.get('uuid'),
        name=data.get('note') or data.get('address_comment') or data['code'],
        address=location.get('address') or '',
        address_full=location.get('address_full') or '',
        address_comment=data.get('address_comment') or '',
        cdek_city=city,
        pvz_type=data.get('type') or CDEKPickupPoint.PointType.PVZ,
        work_time=data.get('work_time') or '',
        work_time_list=data.get('work_time_list') or [],
        work_time_exception_list=data.get('work_time_exception_list') or [],
        phone=first_phone,
        phones=phones,
        location=_point(location.get('longitude'), location.get('latitude')),
        postal_code=location.get('postal_code') or '',
        is_handout=bool(data.get('is_handout')),
        is_reception=bool(data.get('is_reception')),
        have_cash=bool(data.get('have_cash')),
        have_cashless=bool(data.get('have_cashless')),
        weight_min=data.get('weight_min'),
        weight_max=data.get('weight_max'),
        last_seen_at=seen_at,
        raw_data=data,
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _bulk_upsert_pickup_points(payloads: list[dict], city_map: dict[int, object], seen_at) -> int:
    """Сохраняет страницу доступных для выдачи ПВЗ"""
    from transport_companies.cdek.models import CDEKPickupPoint

    points = []
    for data in payloads:
        location = data.get('location') or {}
        city = city_map.get(location.get('city_code') or location.get('code'))
        if not data.get('is_handout') or city is None:
            continue
        points.append(_pickup_point_from_payload(data, city, seen_at))

    if not points:
        return 0

    CDEKPickupPoint.objects.bulk_create(
        points,
        batch_size=CDEK_SYNC_PAGE_SIZE,
        update_conflicts=True,
        unique_fields=('code',),
        update_fields=(
            'cdek_uuid',
            'name',
            'address',
            'address_full',
            'address_comment',
            'cdek_city',
            'pvz_type',
            'work_time',
            'work_time_list',
            'work_time_exception_list',
            'phone',
            'phones',
            'location',
            'postal_code',
            'is_handout',
            'is_reception',
            'have_cash',
            'have_cashless',
            'weight_min',
            'weight_max',
            'last_seen_at',
            'raw_data',
            'is_active',
            'updated_at',
        ),
    )
    return len(points)


def sync_cdek_pickup_points(
    cdek_city_code: int | None = None,
    *,
    country_codes: tuple[str, ...] | None = None,
    page_size: int = CDEK_SYNC_PAGE_SIZE,
) -> int:
    """Постранично синхронизирует ПВЗ одного города или настроенных стран"""
    from cdek.apps.office.filters import OfficeFilter

    from transport_companies.cdek.models import CDEKCity, CDEKPickupPoint

    country_codes = country_codes or tuple(settings.CDEK_SYNC_COUNTRY_CODES)
    cities = CDEKCity.objects.filter(is_active=True)
    if cdek_city_code is not None:
        cities = cities.filter(cdek_code=cdek_city_code)
    city_map = {city.cdek_code: city for city in cities}
    if cdek_city_code is not None and not city_map:
        raise CDEKError(f'CDEKCity с кодом {cdek_city_code} не найден')

    seen_at = timezone.now()
    synced = 0
    scopes = (None,) if cdek_city_code is not None else country_codes

    try:
        client = get_cdek_client()
        for country_code in scopes:
            for page in range(CDEK_SYNC_MAX_PAGES):
                response = client.office.get(
                    OfficeFilter(
                        city_code=cdek_city_code,
                        country_code=country_code,
                        size=page_size,
                        page=page,
                    )
                )
                offices = response.get('result', [])
                payloads = [_api_data(office) for office in offices]
                synced += _bulk_upsert_pickup_points(payloads, city_map, seen_at)
                if len(offices) < page_size:
                    break
            else:
                raise CDEKError('CDEK API превысил допустимое число страниц ПВЗ')
    except CDEKError:
        raise
    except CDEKException as exc:
        raise CDEKError(f'Ошибка CDEK API при загрузке ПВЗ: {exc}') from exc
    except Exception as exc:
        raise CDEKError(f'Непредвиденная ошибка при загрузке ПВЗ CDEK: {exc}') from exc

    stale_points = CDEKPickupPoint.objects.filter(is_active=True).filter(
        Q(last_seen_at__lt=seen_at) | Q(last_seen_at__isnull=True)
    )
    if cdek_city_code is not None:
        stale_points = stale_points.filter(cdek_city__cdek_code=cdek_city_code)
    else:
        stale_points = stale_points.filter(cdek_city__region__country__code__in=country_codes)
        if synced == 0 and stale_points.exists():
            raise CDEKError('CDEK API вернул пустой справочник ПВЗ; деактивация отменена')
    stale_points.update(is_active=False)

    from transport_companies.common.services import publish_cdek_points

    publish_cdek_points(CDEKPickupPoint.objects.filter(cdek_city__in=cities))

    logger.info('CDEK ПВЗ синхронизированы: город=%s, обновлено=%s', cdek_city_code, synced)
    return synced


def sync_cdek_reference_data(*, country_codes: tuple[str, ...] | None = None) -> dict:
    """Обновляет географию и ПВЗ CDEK в правильном порядке"""
    country_codes = country_codes or tuple(settings.CDEK_SYNC_COUNTRY_CODES)
    geography = sync_cdek_regions(country_codes=country_codes)
    cities = sync_cdek_cities(country_codes=country_codes)
    linked = link_cdek_geography()
    pickup_points = sync_cdek_pickup_points(country_codes=country_codes)
    return {**geography, 'cities': cities, 'pickup_points': pickup_points, 'linked': linked}
