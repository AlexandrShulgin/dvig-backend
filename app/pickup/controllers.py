from typing import Annotated

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.contrib.gis.geos import Point
from django.contrib.gis.measure import D

from pydantic import Field

from common.api import cache_response
from transport_companies.common.constants import PICKUP_POINT_SEARCH_RADIUS_KM

from .models import PickupPoint, PickupPointWorkingHours
from .schemas import PickupPointSchema

from ninja import Query
from ninja_extra import http_get, api_controller
from ninja.errors import HttpError
from ninja.decorators import decorate_view


@api_controller('pickup', tags=['pickup'])
class PickupPointController:
    """Публичный список сетевых пунктов выдачи заказов"""

    @staticmethod
    def _base_queryset():
        return (
            PickupPoint.objects.filter(is_active=True)
            .select_related('point_type')
            .prefetch_related(
                Prefetch('working_hours', queryset=PickupPointWorkingHours.objects.order_by('weekday')),
            )
            .order_by('name')
        )

    @http_get(
        path='pickup_points',
        response=list[PickupPointSchema],
        summary='Список сетевых ПВЗ с координатами и графиком работы',
    )
    @decorate_view(cache_response(60 * 15))
    def get_pickup_points(
        self,
        city_id: int | None = None,
        latitude: Annotated[float | None, Query(), Field(ge=-90, le=90, allow_inf_nan=False)] = None,
        longitude: Annotated[float | None, Query(), Field(ge=-180, le=180, allow_inf_nan=False)] = None,
    ):
        """Активные сетевые ПВЗ для выбора в чекауте и отрисовки на карте.

        С `city_id` — только выбранного города. `location` — координаты
        `{srid, longitude, latitude}` для маркера на карте. `working_hours[]` —
        график по дням недели `{weekday: 1..7, weekday_display, opens_at,
        closes_at, is_closed}`; незаполненные дни не возвращаются.
        `id` передаётся в checkout как `network_pickup_point_id`. Кеш 15 мин.
        Пара `latitude`, `longitude` ограничивает выдачу общим радиусом поиска 75 км
        """

        queryset = self._base_queryset()
        if (latitude is None) != (longitude is None):
            raise HttpError(422, 'Передайте latitude и longitude вместе')
        if latitude is not None:
            queryset = queryset.filter(
                location__distance_lte=(Point(longitude, latitude, srid=4326), D(km=PICKUP_POINT_SEARCH_RADIUS_KM))
            )
        if city_id is not None:
            queryset = queryset.filter(city_id=city_id)

        return queryset

    @http_get(
        path='pickup_points/{int:pickup_point_id}',
        response=PickupPointSchema,
        summary='Сетевой ПВЗ по ID',
    )
    def get_pickup_point(self, pickup_point_id: int):
        """Сетевой ПВЗ по ID — той же формы, что элементы списка. 404 — не найден или неактивен."""
        return get_object_or_404(self._base_queryset(), id=pickup_point_id)
