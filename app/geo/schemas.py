from common.schemas import BaseSchema, PointField, TimeZoneField


class CountrySchema(BaseSchema):
    id: int
    name: str
    iso_code: str


class DistrictSchema(BaseSchema):
    id: int
    name: str


class RegionSchema(BaseSchema):
    id: int
    name: str
    iso_code: str
    timezone: TimeZoneField | None = None
    country: CountrySchema
    district: DistrictSchema


class CitySchema(BaseSchema):
    id: int
    name: str
    name_loct: str
    name_gent: str
    full_name: str
    slug: str | None = None
    timezone: TimeZoneField | None = None
    region: RegionSchema
    location: PointField | None = None
    is_capital: bool
    is_city: bool

    @staticmethod
    def resolve_full_name(obj):
        return obj.__str__()


class CityShortSchema(BaseSchema):
    id: int
    name: str
    name_loct: str
    name_gent: str
    full_name: str
    slug: str | None = None
    timezone: TimeZoneField | None = None
    is_capital: bool
    is_city: bool

    @staticmethod
    def resolve_full_name(obj):
        return obj.__str__()
