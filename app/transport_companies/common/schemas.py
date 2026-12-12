from datetime import datetime

from common.schemas import BaseSchema, PointField


class CarrierPickupPointSchema(BaseSchema):
    id: int
    carrier_code: str
    external_code: str
    city_id: int | None
    name: str
    address: str
    location: PointField
    point_type: str
    work_time: str
    work_time_list: list[dict]
    work_time_exceptions: list[dict]
    phones: list[dict]
    weight_min: float | None
    weight_max: float | None
    last_seen_at: datetime | None = None
    selectable: bool
    unavailable_reason: str | None = None

    @staticmethod
    def resolve_selectable(obj):
        return bool(obj.city_id and obj.city.is_active and obj.carrier_code in ('cdek', 'dellin'))

    @staticmethod
    def resolve_unavailable_reason(obj):
        if not obj.city_id or not obj.city.is_active:
            return 'Пункт ещё не сопоставлен с доступным городом'
        if obj.carrier_code not in ('cdek', 'dellin'):
            return 'Получение этим перевозчиком пока недоступно'
        return None
