from typing import Literal

from datetime import datetime

from pydantic import Field

from geo.schemas import CityShortSchema
from common.schemas import BaseSchema, PointField

from ninja import Schema


class ReceivingItemInput(Schema):
    stock_item_id: int = Field(ge=1)
    quantity: int = Field(ge=1)


class ReceivingOptionsInput(Schema):
    city_id: int
    items: list[ReceivingItemInput] = Field(min_length=1, max_length=100)


class ReceivingTimeSchema(BaseSchema):
    ready_at: datetime | None = None
    delivery_minutes: int | None = None
    delivery_time: str | None = None


class ReceivingDetailSchema(ReceivingTimeSchema):
    code: str


class ReceivingPointSchema(ReceivingTimeSchema):
    id: int
    name: str
    address: str
    city: CityShortSchema
    location: PointField | None = None
    requires_transfer: bool
    pickup_price: int = 0
    delivery_method: str


class ReceivingMethodSchema(ReceivingTimeSchema):
    code: str
    name: str
    status: Literal['available', 'unavailable', 'needs_details']
    reason: str | None = None
    price: int | None = None
    map_carriers: list[str] = []
    delivery_time: str | None = None
    price_type: Literal['fixed', 'carrier_tariff'] = 'fixed'


class ReceivingOptionsSchema(Schema):
    city_id: int
    methods: list[ReceivingMethodSchema]
    stores: list[ReceivingPointSchema]
    network_pickup_points: list[ReceivingPointSchema]
