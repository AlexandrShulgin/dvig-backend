from common.api import cache_response

from .models import CDEKPickupPoint
from .schemas import CDEKPickupPointSchema

from ninja_extra import http_get, api_controller
from ninja.decorators import decorate_view


@api_controller('transport/cdek', tags=['transport'])
class CDEKController:
    """Публичный справочник ПВЗ CDEK"""

    @http_get(
        path='pickup-points',
        response=list[CDEKPickupPointSchema],
        summary='Список ПВЗ CDEK с координатами и графиком работы',
    )
    @decorate_view(cache_response(60 * 15))
    def get_pickup_points(self, city_id: int | None = None):
        """Возвращает активные ПВЗ, опционально отфильтрованные по нашему городу"""
        queryset = (
            CDEKPickupPoint.objects.filter(is_active=True, is_handout=True, location__isnull=False)
            .select_related('cdek_city')
            .order_by('cdek_city__cdek_name', 'address')
        )
        if city_id is not None:
            queryset = queryset.filter(cdek_city__city_id=city_id)
        return queryset

    @http_get('tariffs', response=list[dict], summary='Ориентировочные тарифы по городам и весу')
    @decorate_view(cache_response(60 * 10))
    def get_tariffs(self, from_city_id: int, to_city_id: int, weight_grams: int):
        from .models import CDEKCity
        from .services import calculate_cdek_delivery
        from .exceptions import CDEKError

        from ninja.errors import HttpError

        if not 1 <= weight_grams <= 1000000:
            raise HttpError(422, 'Вес должен быть от 1 до 1000000 граммов')
        codes = {}
        for city_id in (from_city_id, to_city_id):
            matches = list(
                CDEKCity.objects.filter(city_id=city_id, is_active=True).values_list('cdek_code', flat=True)[:2]
            )
            if len(matches) != 1:
                raise HttpError(422, 'Нет однозначной привязки города к CDEK')
            codes[city_id] = matches[0]
        try:
            return calculate_cdek_delivery(
                from_cdek_code=codes[from_city_id],
                to_cdek_code=codes[to_city_id],
                weight_grams=weight_grams,
            )
        except CDEKError as error:
            raise HttpError(502, 'Сервис расчёта CDEK временно недоступен') from error
