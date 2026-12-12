from typing import Annotated, TypedDict

from datetime import time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.gis.geos import Point

from pydantic import ConfigDict, BeforeValidator, PlainSerializer
from phonenumber_field.phonenumber import PhoneNumber

from ninja import Schema


def parse_phone_number(value: int | str | None) -> PhoneNumber | Exception | None:
    if value is None or value == '':
        return None
    if isinstance(value, PhoneNumber):
        return value
    if isinstance(value, str):
        return PhoneNumber.from_string(value)
    raise ValueError('Invalid phone number')


def serialize_phone_number(value: PhoneNumber | None) -> str | None:
    return value.as_e164 if value is not None else None


PhoneNumberField = Annotated[
    PhoneNumber | None,
    BeforeValidator(parse_phone_number),
    PlainSerializer(
        serialize_phone_number,
        return_type=str | None,
    ),
]


TimeZoneField = Annotated[
    ZoneInfo | None,
    BeforeValidator(lambda val: ZoneInfo(val) if isinstance(val, str) else val),
    PlainSerializer(lambda val: str(val) if val else None, return_type=str | None),
]


class PointInputJson(TypedDict):
    longitude: float
    latitude: float


class PointOutputJson(TypedDict):
    srid: int
    longitude: float
    latitude: float


PointField = Annotated[
    Point | None,
    BeforeValidator(
        lambda val: Point(x=val['longitude'], y=val['latitude'], srid=settings.SRID) if isinstance(val, dict) else val,
        json_schema_input_type=PointInputJson | None,
    ),
    PlainSerializer(
        lambda val: {'srid': val.srid, 'longitude': val.x, 'latitude': val.y} if val else None,
        return_type=PointOutputJson | None,
    ),
]


class BaseSchema(Schema):
    """Базовая схема для всех объектов"""

    model_config = ConfigDict(from_attributes=True, arbitrary_types_allowed=True)


class WorkingHoursSchema(BaseSchema):
    """День графика работы точки (ПВЗ, магазин, склад)"""

    weekday: int
    weekday_display: str
    opens_at: time | None = None
    closes_at: time | None = None
    is_closed: bool = False

    @staticmethod
    def resolve_weekday_display(obj) -> str:
        return obj.get_weekday_display()
