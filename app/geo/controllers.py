from ipaddress import ip_address

from django.db import IntegrityError
from django.db.models import Q, Case, When, Value, IntegerField
from django.shortcuts import get_object_or_404
from django.contrib.postgres.search import TrigramSimilarity

from django_redis import get_redis_connection

from common.api import cache_response, normalize_query
from utils.dadata import dadata
from project.throttling import ServiceAuthRateThrottle, ServiceScopedAnonRateThrottle
from geo.services.dadata import DadataLocalityError, fetch_dadata_locality

from .models import City, Region, Country, District
from .schemas import CitySchema, RegionSchema, CountrySchema, DistrictSchema

from ninja import Body
from ninja_extra import http_get, http_post, api_controller
from ninja.errors import HttpError
from ninja.decorators import decorate_view
from ninja.pagination import paginate, PageNumberPagination


def _validate_city_in_dadata(city_fias_id: str, expected_region_iso: str | None = None) -> dict:
    """
    Проверяем, что город/посёлок существует в DaData по FIAS.
    При успехе возвращаем canonical-данные DaData
    """

    if not city_fias_id:
        raise HttpError(status_code=400, message='ФИАС обязателен')

    try:
        data = fetch_dadata_locality(city_fias_id)
    except DadataLocalityError as exc:
        raise HttpError(status_code=400, message=str(exc)) from exc
    except Exception as exc:
        raise HttpError(status_code=400, message='Не удалось проверить город') from exc

    allowed_region_iso_codes = {
        data.get('region_iso_code'),
        data.get('source_region_iso_code'),
    }
    if expected_region_iso and expected_region_iso not in allowed_region_iso_codes:
        raise HttpError(status_code=400, message='Регион не совпадает с данными')

    return data


def _validate_public_geo_payload(data: dict) -> None:
    if len(data) > 128:
        raise HttpError(status_code=400, message='Payload too large')

    for key, value in data.items():
        if len(str(key)) > 64:
            raise HttpError(status_code=400, message='Invalid payload key')
        if isinstance(value, (dict, list, tuple, set)):
            raise HttpError(status_code=400, message='Nested payload is not allowed')
        if isinstance(value, str) and len(value) > 256:
            raise HttpError(status_code=400, message='Payload value is too long')


def _get_dadata_locality_suggestions(query: str) -> list[dict]:
    """Возвращает подсказки DaData только на уровне населённого пункта"""

    try:
        suggestions: list[dict] = dadata.suggest(name='address', query=query, count=10, language='ru')
    except Exception as exc:
        raise HttpError(status_code=400, message='Не удалось получить подсказки') from exc

    localities: list[dict] = []
    for item in suggestions or []:
        data = item.get('data') or {}
        if not (data.get('city_fias_id') or data.get('settlement_fias_id')):
            continue
        if data.get('street_fias_id') or data.get('house_fias_id'):
            continue

        localities.append(data)

    return localities


def _create_cities_from_dadata_suggestions(suggestions: list[dict]) -> list[int]:
    """Создаёт города и сёла из подсказок DaData и возвращает их идентификаторы"""

    city_ids: list[int] = []
    for data in suggestions:
        try:
            city, _ = City.get_or_create_from_dadata(data)
        except Country.DoesNotExist, IntegrityError, KeyError, TypeError, ValueError:
            continue

        if city.id not in city_ids:
            city_ids.append(city.id)

    return city_ids


@api_controller('geo', tags=['geo'])
class GEOController:
    """Контроллер для работы с городами"""

    # Страны

    @http_get(path='countries', summary='Получить список стран', response=list[CountrySchema])
    @decorate_view(cache_response(60 * 60 * 8))
    def get_countries(self):
        return Country.objects.all()

    # Федеральные округа

    @http_get(path='districts', summary='Получить список федеральных округов', response=list[DistrictSchema])
    @decorate_view(cache_response(60 * 60 * 8))
    def get_districts(self):
        return District.objects.all()

    # Регионы

    @http_get(path='regions', summary='Получить список регионов', response=list[RegionSchema])
    @decorate_view(cache_response(60 * 60 * 8))
    def get_regions(self):
        return Region.objects.select_related('country', 'district').all()

    # Города

    @http_get(path='cities', summary='Получить список городов', response=list[CitySchema])
    @paginate(PageNumberPagination)
    def get_cities(self):
        return City.objects.select_related('region', 'region__district', 'region__country').all()

    @http_get(
        path='cities/search',
        summary='Найти город',
        response=list[CitySchema],
        throttle=[ServiceScopedAnonRateThrottle('30/m'), ServiceAuthRateThrottle('90/m')],
    )
    @paginate(PageNumberPagination)
    def search_city(self, query: str):
        """Ищет город в БД, а при отсутствии результатов создаёт подсказки DaData"""

        query = normalize_query(query)
        if len(query) < 2 or len(query) > 64:
            return City.objects.none()

        cities = (
            City.objects.annotate(
                similarity=TrigramSimilarity('name', query),
                starts_with=Case(
                    When(name__istartswith=query, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
            )
            # icontains оставлен для коротких запросов и подстрок,
            # где похожесть триграмм ниже порога («бург» → «Оренбург»)
            .filter(Q(similarity__gt=0.2) | Q(name__icontains=query))
            .order_by('-starts_with', '-similarity', 'name')
            .select_related('region', 'region__district', 'region__country')
        )
        if cities.exists():
            return cities

        city_ids = _create_cities_from_dadata_suggestions(_get_dadata_locality_suggestions(query))
        return (
            City.objects.filter(id__in=city_ids)
            .select_related('region', 'region__district', 'region__country')
            .order_by('name')
        )

    @http_get(path='cities/{city_id}', summary='Получить город по ID', response=CitySchema)
    def get_city(self, city_id: int):
        return get_object_or_404(
            City.objects.select_related('region', 'region__district', 'region__country'), id=city_id
        )

    # Вспомогательные методы

    @http_get(
        path='location',
        summary='Получить текущий город',
        response={200: CitySchema, 400: dict, 404: dict},
        throttle=[ServiceScopedAnonRateThrottle('5/m'), ServiceAuthRateThrottle('10/m')],
    )
    def get_location(self, request, ip: str | None = None):
        """
        Возвращает информацию о текущем городе пользователя, определённом по IP-адресу

        **Параметры:**
        - `ip` (опционально): конкретный IP-адрес для определения города
          Должен быть валидным IPv4 или IPv6 адресом
          Если не указан, используется IP клиента из запроса

        **Примеры запросов:**
        - GET /api/location/ - определить город по IP клиента
        - GET /api/location/?ip=8.8.8.8 - определить город для конкретного IP
        - GET /api/location/?ip=2001:0db8:85a3:0000:0000:8a2e:0370:7334 - IPv6

        **Логика работы:**
        1. Приоритетно использует IP из query-параметра `ip`, если он передан и валиден
        2. Если параметр `ip` не передан, определяет IP клиента из запроса
        3. Проверяет кэш в Redis (ключ `city_ip:{ip}`, TTL=24 часа)
        4. Если кэш пуст, использует DaData API для геолокации IP
        5. Создаёт или получает город в БД (модель City) на основе данных DaData
        6. Кэширует результат в Redis на 24 часа

        **Коды ответов:**
        - 200: Город успешно определен
        - 400: Некорректный IP-адрес в параметре
        - 404: Не удалось определить город
        """

        # TODO: Возможно стоит вернуть
        # if ip and request.client_ip and ip != request.client_ip:
        #     raise HttpError(status_code=403, message='Запрещено определять город по чужому IP')

        # Определяем IP для геолокации
        client_ip = ip or request.client_ip

        # Проверяем, что IP получен и не локальный
        if not client_ip:
            raise HttpError(status_code=404, message='Не удалось определить IP адрес')

        try:
            ip_obj = ip_address(client_ip)
            # Проверяем на локальные/частные адреса
            if ip_obj.is_loopback or ip_obj.is_private:
                raise HttpError(status_code=404, message='Для локальных адресов определение города недоступно')
        except Exception as exc:
            raise HttpError(status_code=400, message='Некорректный формат IP-адреса') from exc

        # Ищем город привязанный к этому IP в Redis
        redis = get_redis_connection('default')

        cache_key: str = f'city_ip:{client_ip}'
        if cached_city_id := redis.get(cache_key):
            city: City = City.objects.select_related('region', 'region__country', 'region__district').get(
                id=cached_city_id
            )
            return CitySchema.model_validate(city)

        # Если не получилось, ищем уже в DaData
        try:
            result = dadata.iplocate(client_ip)
            if not result:
                raise HttpError(status_code=404, message='Не удалось определить город')
            data = result.get('data')
        except Exception as exc:
            raise HttpError(status_code=404, message='Не удалось определить город') from exc

        # Если и DaData ничего не вернула...
        if not data:
            raise HttpError(status_code=404, message='Не удалось определить город')

        # Если вернула, создаём его в БД
        city, _ = City.get_or_create_from_dadata(data)
        city: City = City.objects.select_related('region', 'region__country', 'region__district').get(id=city.id)

        # Сохраняем пользователю выбранный город в БД
        if request.user and request.user.is_authenticated and request.user.city != city:
            request.user.city = city
            request.user.save(update_fields=['city'])

        # И записываем его в кеш на 24 часа
        redis.setex(cache_key, 60 * 60 * 24, city.id)

        return CitySchema.model_validate(city)

    @http_get(
        path='location/search',
        summary='Поиск городов по названию в DaData',
        response={200: list, 400: dict, 404: dict},
        throttle=[ServiceScopedAnonRateThrottle('30/m'), ServiceAuthRateThrottle('90/m')],
    )
    def search_city_by_name(self, request, query: str):
        """Возвращает список подсказок городов из DaData по названию"""

        # Проверяем, что IP получен и не локальный
        if not request.client_ip:
            raise HttpError(status_code=404, message='Не удалось определить IP адрес')

        query = normalize_query(query)
        if len(query) < 2 or len(query) > 64:
            raise HttpError(status_code=400, message='Некорректная длина запроса')

        return _get_dadata_locality_suggestions(query)

    @http_post(
        path='location/create',
        summary='Создание города из DaData',
        response={200: CitySchema, 400: dict, 404: dict},
        throttle=[ServiceScopedAnonRateThrottle('10/m'), ServiceAuthRateThrottle('30/m')],
    )
    def create_city_from_dadata(self, request, data: dict = Body(...)):  # noqa: B008
        """
        Создаёт (или обновляет) город и связанные регион/округ по данным DaData

        Возвращает объект города из нашей БД
        """

        # Проверяем, что IP получен и не локальный
        if not request.client_ip:
            raise HttpError(status_code=404, message='Не удалось определить IP адрес')

        _validate_public_geo_payload(data)

        best_fias: str | None = data.get('city_fias_id') or data.get('settlement_fias_id')
        if not best_fias:
            raise HttpError(status_code=400, message='city_fias_id или settlement_fias_id обязателен')

        # Подтверждаем существование в DaData и берём каноничные поля, чтобы нельзя было подложить произвольные данные
        validated_data = _validate_city_in_dadata(
            city_fias_id=best_fias,
            expected_region_iso=data.get('region_iso_code'),
        )

        # Используем данные DaData; оставляем только нужные поля, остальные идут как есть (extra='allow')
        data.update(validated_data)

        try:
            city, _ = City.get_or_create_from_dadata(data)
        except Exception as exc:
            raise HttpError(status_code=400, message='Не удалось создать город') from exc

        city = City.objects.select_related('region', 'region__country', 'region__district').get(id=city.id)

        return CitySchema.model_validate(city)
