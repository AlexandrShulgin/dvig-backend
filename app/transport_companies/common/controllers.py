from typing import Annotated

from django.db.models import Q
from django.contrib.gis.geos import Point, Polygon
from django.contrib.gis.measure import D
from django.contrib.gis.db.models.functions import Distance

from pydantic import Field

from .models import CarrierPickupPoint
from .schemas import CarrierPickupPointSchema
from .constants import PICKUP_POINT_SEARCH_RADIUS_KM

from ninja import Query
from ninja_extra import route, api_controller
from ninja.errors import HttpError


@api_controller('transport', tags=['transport'])
class TransportController:
    @route.get('/pickup-points', response=list[CarrierPickupPointSchema], url_name='carrier_pickup_points')
    def pickup_points(
        self,
        city_id: int | None = None,
        carrier_code: str | None = None,
        bbox: str | None = None,
        after_id: int = 0,
        limit: Annotated[int, Query(...), Field(ge=1, le=500)] = 100,
        latitude: Annotated[float | None, Query(), Field(ge=-90, le=90, allow_inf_nan=False)] = None,
        longitude: Annotated[float | None, Query(), Field(ge=-180, le=180, allow_inf_nan=False)] = None,
    ):
        """Возвращает ПВЗ по расстоянию от координат в пределах радиуса поиска, без координат — по ID

        after_id — ID последнего ПВЗ предыдущей страницы при тех же фильтрах и координатах
        """
        points = CarrierPickupPoint.objects.filter(
            is_active=True, is_handout=True, location__isnull=False
        ).select_related('city')
        if (latitude is None) != (longitude is None):
            raise HttpError(422, 'Передайте latitude и longitude вместе')
        if latitude is not None:
            origin = Point(longitude, latitude, srid=4326)
            points = points.filter(location__distance_lte=(origin, D(km=PICKUP_POINT_SEARCH_RADIUS_KM))).annotate(
                distance=Distance('location', origin)
            )
        if city_id is not None:
            points = points.filter(city_id=city_id)
        if carrier_code:
            points = points.filter(carrier_code=carrier_code)
        if bbox:
            try:
                west, south, east, north = map(float, bbox.split(','))
                if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                    raise ValueError
            except ValueError:
                raise HttpError(422, 'bbox: ожидается west,south,east,north') from None
            points = points.filter(location__within=Polygon.from_bbox((west, south, east, north)))
        if latitude is not None:
            if after_id:
                cursor = points.filter(pk=after_id).values('distance').first()
                if cursor is None:
                    return points.none()
                points = points.filter(
                    Q(distance__gt=cursor['distance']) | Q(distance=cursor['distance'], id__gt=after_id)
                )
            return points.order_by('distance', 'id')[:limit]
        return points.filter(id__gt=after_id).order_by('id')[:limit]
