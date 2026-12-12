from datetime import datetime

from common.schemas import BaseSchema, PointField, WorkingHoursSchema


class PickupPointTypeSchema(BaseSchema):
    """Тип партнёрского ПВЗ (CDEK, OZON и т.д.)"""

    id: int
    code: str
    name: str


class PickupPointSchema(BaseSchema):
    """Сетевой ПВЗ: выбор в чекауте и отрисовка на карте"""

    id: int
    name: str
    slug: str
    address: str
    location: PointField | None = None
    phone: str = ''
    city_id: int
    pickup_price: int = 0
    point_type: PickupPointTypeSchema | None = None
    working_hours: list[WorkingHoursSchema] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_working_hours(obj) -> list:
        return list(obj.working_hours.all())
