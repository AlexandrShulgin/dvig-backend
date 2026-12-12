from common.schemas import BaseSchema


class VehicleMarkShortSchema(BaseSchema):
    id: int
    name: str
    slug: str


class VehicleModelShortSchema(BaseSchema):
    id: int
    mark: VehicleMarkShortSchema
    name: str
    slug: str


class VehicleGenerationShortSchema(BaseSchema):
    id: int
    model: VehicleModelShortSchema
    name: str
    slug: str
    number: int | None = None


class VehicleBodyTypeSchema(BaseSchema):
    id: int
    name: str
    doors: int | None = None
    full_name: str


class VehicleBodyShortSchema(BaseSchema):
    id: int
    body_type: VehicleBodyTypeSchema
    code: str
    public_code: str


class VehicleEngineShortSchema(BaseSchema):
    id: int
    code: str


class VehicleModificationShortSchema(BaseSchema):
    id: int
    name: str = ''


class VehicleComplectationShortSchema(BaseSchema):
    id: int
    name: str


class VehicleOptionSchema(BaseSchema):
    id: int | None
    label: str
    slug: str | None = None
    count: int = 0


class VehicleMarkSchema(VehicleOptionSchema):
    # drom_id: int | None = None
    name: str
    slug: str
    is_domestic: bool
    sort_order: int = 0


class VehicleModelSchema(VehicleOptionSchema):
    mark_id: int
    name: str
    slug: str


class VehicleGenerationSchema(VehicleOptionSchema):
    model_id: int
    name: str
    number: int | None = None
    from_year: int | None = None
    to_year: int | None = None
    years: str = ''


class VehicleBodySchema(VehicleOptionSchema):
    id: int | None
    code: str | None = None
    body_type: str | None = None
    is_any: bool = False


class VehicleEngineSchema(VehicleOptionSchema):
    id: int
    code: str
    volume_l: str | None = None
    fuel: str
    fuel_label: str
    modification_ids: list[int]


class VehicleEngineGroupSchema(BaseSchema):
    key: str
    label: str
    count: int
    engines: list[VehicleEngineSchema]


class VehicleComplectationSchema(VehicleOptionSchema):
    id: int
    drom_id: int | None = None
    modification_id: int
    body_id: int
    engine_id: int
    transmission: str
    transmission_label: str
    drive: str
    drive_label: str
    power_hp: int | None = None
    specifications: dict | None = None
