from common.schemas import BaseSchema, PointField


class CDEKPickupPointSchema(BaseSchema):
    """ПВЗ CDEK для выбора на карте"""

    id: int
    code: str
    name: str
    address: str
    address_full: str
    address_comment: str
    city_id: int | None
    pvz_type: str
    location: PointField | None = None
    postal_code: str
    work_time: str
    work_time_list: list[dict]
    work_time_exception_list: list[dict]
    phones: list[dict]
    is_handout: bool
    is_reception: bool
    have_cash: bool
    have_cashless: bool
    weight_min: float | None = None
    weight_max: float | None = None

    @staticmethod
    def resolve_city_id(obj) -> int | None:
        return obj.cdek_city.city_id
