from datetime import date, datetime

from geo.schemas import CityShortSchema
from common.schemas import BaseSchema, PointField
from seller.schemas import SellerSchema, SellerShortSchema
from vehicle.schemas import (
    VehicleBodyShortSchema,
    VehicleEngineShortSchema,
    VehicleGenerationShortSchema,
    VehicleModificationShortSchema,
    VehicleComplectationShortSchema,
)

from .oem import parse_oem_codes
from .models import Product, ProductRelationTypeChoices
from .installation import InstallationPosition, get_installation_positions, INSTALLATION_POSITION_ORDER


class UnitSchema(BaseSchema):
    id: int
    name: str
    symbol: str = ''
    description: str = ''


class ProductStockOptionSchema(BaseSchema):
    """Вариант остатка товара на складе для выбора при оформлении"""

    stock_item_id: int
    warehouse_id: int
    warehouse_name: str
    seller_id: int
    supplier_code: str | None = None
    warehouse_type: str
    price: int
    old_price: int | None = None  # цена до скидки (зачёркнутая); null — скидки нет
    available_qty: int
    distance_km: float | None = None
    city: CityShortSchema | None = None
    is_local: bool = False
    receiving_city: CityShortSchema | None = None
    receiving_methods: list[str] = []
    store_id: int | None = None
    network_pickup_point_id: int | None = None
    requires_transfer: bool = False
    created_at: datetime
    updated_at: datetime


class BrandSchema(BaseSchema):
    id: int
    name: str
    slug: str
    is_oem: bool = False
    logo: str | None = None

    @staticmethod
    def resolve_logo(obj):
        return obj.image.url if obj.image else None


class ProductOemSchema(BaseSchema):
    oem: str
    oem_codes: list[str]

    @staticmethod
    def resolve_oem(obj) -> str:
        if isinstance(obj, Product):
            return obj.legacy_oem
        if isinstance(obj, dict):
            return obj.get('oem') or next(iter(obj.get('oem_codes', [])), '')
        return obj.oem

    @staticmethod
    def resolve_oem_codes(obj) -> list[str]:
        if isinstance(obj, Product):
            return obj.effective_oem_codes
        if isinstance(obj, dict):
            return obj.get('oem_codes') or parse_oem_codes(obj.get('oem') or '')
        return obj.oem_codes


class ProductSummarySchema(ProductOemSchema):
    """Краткая карточка товара для вложенных ответов API"""

    id: int
    name: str
    slug: str
    sku: str
    brand_name: str | None = None
    images: list[str] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_brand_name(obj) -> str | None:
        if isinstance(obj, dict):
            return obj.get('brand_name')
        if not hasattr(obj, 'brand_id'):
            return getattr(obj, 'brand_name', None)
        return obj.brand.name if obj.brand_id else None

    @staticmethod
    def resolve_images(obj) -> list[str]:
        pictures = getattr(obj, 'prefetched_pictures', None)
        if pictures is not None:
            return [picture.image.url for picture in pictures]
        if isinstance(obj, dict):
            return obj.get('images', [])
        return getattr(obj, 'images', [])


class CategoryShortSchema(BaseSchema):
    id: int
    name: str
    slug: str


class CategorySchema(CategoryShortSchema):
    icon_url: str | None = None
    image_url: str | None = None
    children: list[CategorySchema] | None = None

    class Config:
        from_attributes = True


class CategoryFilter(BaseSchema):
    name: str | None = None
    parent_id: int | None = None


class PartTypeFilter(BaseSchema):
    id: int
    name: str
    category_id: int | None = None


class PartTypeSchema(BaseSchema):
    id: int
    name: str
    slug: str
    category: CategoryShortSchema | None = None

    class Config:
        from_attributes = True


class AttributeChoiceSchema(BaseSchema):
    id: int
    value: str
    sort_order: int = 0


class AttributeSchema(BaseSchema):
    id: int
    unit: UnitSchema
    name: str
    data_type: str
    is_filterable: bool
    is_required: bool
    is_global: bool
    sort_order: int = 0
    choices: list[AttributeChoiceSchema] = []


class CategoryAttributeSchema(BaseSchema):
    id: int | None = None
    category: CategoryShortSchema
    attribute: AttributeSchema
    is_required_in_category: bool
    sort_order: int = 0
    # Варианты enum доступны во вложенном attribute.choices


class ProductAttributeValueSchema(BaseSchema):
    id: int
    attribute: AttributeSchema
    value_choice: AttributeChoiceSchema | None = None
    value_string: str | None = None
    value_integer: int | None = None
    value_float: float | None = None
    value_boolean: bool | None = None
    value_date: date | None = None


class ProductVehicleFitmentSchema(BaseSchema):
    id: int
    generation: VehicleGenerationShortSchema
    body: VehicleBodyShortSchema | None = None
    engine: VehicleEngineShortSchema | None = None
    modification: VehicleModificationShortSchema | None = None
    complectation: VehicleComplectationShortSchema | None = None
    accuracy_level: str
    comment: str = ''


class ProductStockWarehouseSchema(BaseSchema):
    id: int
    name: str
    address: str
    location: PointField | None = None
    city: CityShortSchema | None = None

    @staticmethod
    def resolve_city(obj):
        return obj.seller_branch.city if obj.seller_branch_id else None


class ProductStockPublicSchema(BaseSchema):
    id: int
    warehouse: ProductStockWarehouseSchema
    available_qty: int
    price: int
    old_price: int | None = None  # цена до скидки (зачёркнутая); null — скидки нет
    created_at: datetime
    updated_at: datetime


class ProductAnalogueProductSchema(BaseSchema):
    """Минимальная карточка аналога (вложенный Product)"""

    id: int
    sku: str
    brand: BrandSchema | None = None
    created_at: datetime
    updated_at: datetime


class ProductAnalogueSchema(BaseSchema):
    """Связь товара из каталога"""

    analogue: ProductAnalogueProductSchema
    relation_type: str
    # source: str


class PairedProductSchema(ProductAnalogueProductSchema):
    name: str
    slug: str
    installation_positions: list[InstallationPosition]


class SelectedProductOfferSchema(BaseSchema):
    stock_item_id: int
    warehouse_id: int
    city: CityShortSchema | None
    is_local: bool
    distance_km: float | None
    price: int
    old_price: int | None = None
    available_qty: int
    receiving_methods: list[str]
    receiving_city: CityShortSchema | None = None
    store_id: int | None = None
    network_pickup_point_id: int | None = None
    requires_transfer: bool = False


class ProductAvailabilitySchema(BaseSchema):
    selected_offer: SelectedProductOfferSchema | None = None
    min_price: int | None = None
    global_min_price: int | None = None
    in_stock: bool = False

    @staticmethod
    def resolve_min_price(obj):
        return getattr(obj, 'offer_price', getattr(obj, 'min_price', None))

    @staticmethod
    def resolve_global_min_price(obj):
        return getattr(obj, 'min_price', None)

    @staticmethod
    def resolve_in_stock(obj):
        if hasattr(obj, 'offer_price'):
            return obj.offer_price is not None
        return bool(getattr(obj, 'in_stock', False))


class ProductSchema(ProductAvailabilitySchema, ProductOemSchema):
    id: int
    seller: SellerSchema
    brand: BrandSchema | None = None
    category: CategoryShortSchema
    part_type: PartTypeSchema
    sku: str
    name: str
    slug: str
    description: str | None = None
    is_original: bool | None = None
    is_discounted: bool | None = None
    is_used: bool = False  # false — товар новый (по умолчанию), true — Б/У
    attribute_values: list[ProductAttributeValueSchema] = []
    vehicle_fitments: list[ProductVehicleFitmentSchema] = []
    stock_items: list[ProductStockPublicSchema] = []
    analogues: list[ProductAnalogueSchema] = []
    installation_positions: list[InstallationPosition] = []
    paired_products: list[PairedProductSchema] = []
    images: list[str] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_analogues(obj):
        return [relation for relation in obj.analogues if relation.relation_type != ProductRelationTypeChoices.PAIR]

    @staticmethod
    def resolve_installation_positions(obj):
        return get_installation_positions(obj.attribute_values.all())

    @staticmethod
    def resolve_paired_products(obj):
        products = {
            relation.analogue_id: relation.analogue
            for relation in obj.analogues
            if relation.relation_type == ProductRelationTypeChoices.PAIR
        }
        variants = []
        for product in products.values():
            product.installation_positions = get_installation_positions(product.installation_position_values)
            if product.installation_positions:
                variants.append(product)
        return sorted(
            variants,
            key=lambda variant: (
                INSTALLATION_POSITION_ORDER[variant.installation_positions[0]],
                variant.sku.casefold(),
                variant.id,
            ),
        )

    @staticmethod
    def resolve_images(obj) -> list[str]:
        pictures = getattr(obj, 'prefetched_pictures', None) or []
        return [picture.image.url for picture in pictures]


class ProductListItemSchema(ProductAvailabilitySchema, ProductOemSchema):
    """Лёгкая карточка товара для списков и поиска.

    Полная карточка (атрибуты, совместимость, остатки, аналоги) — в products/{id}.
    min_price и in_stock материализованы в Product и поддерживаются БД-триггерами.
    """

    vehicle_fitment_requires_check: bool | None = None
    id: int
    name: str
    slug: str
    sku: str
    brand: BrandSchema | None = None
    seller: SellerShortSchema
    category_id: int
    part_type_id: int
    is_used: bool = False  # false — товар новый (по умолчанию), true — Б/У
    is_original: bool | None = None
    stock_items: list[ProductStockPublicSchema] = []
    images: list[str] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_images(obj) -> list[str]:
        pictures = getattr(obj, 'prefetched_pictures', None) or []
        return [picture.image.url for picture in pictures]


class ProductPageSchema(BaseSchema):
    """Страница товаров с курсорной пагинацией"""

    results: list[ProductListItemSchema] = []
    count: int | None = 0
    next: str | None = None
    previous: str | None = None


class ProductCollectionsSchema(BaseSchema):
    may_need: list[ProductListItemSchema] = []
    more_options: list[ProductListItemSchema] = []
    you_bought: list[ProductListItemSchema] = []


class ProductSuggestSchema(BaseSchema):
    """Товар в подсказках поиска"""

    id: int
    name: str
    slug: str
    sku: str
    brand_name: str | None = None
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_brand_name(obj) -> str | None:
        return obj.brand.name if obj.brand_id else None


class CatalogSuggestSchema(BaseSchema):
    """Сгруппированные подсказки автокомплита"""

    suggestions: list[str] = []
    products: list[ProductSuggestSchema] = []
    categories: list[CategoryShortSchema] = []
    part_types: list[PartTypeSchema] = []
    brands: list[BrandSchema] = []


class FacetCountSchema(BaseSchema):
    """Значение фасета-справочника (бренд / тип запчасти) с количеством товаров"""

    id: int
    name: str
    slug: str
    count: int


class PriceRangeSchema(BaseSchema):
    """Диапазон доступных цен в выборке"""

    min: int | None = None
    max: int | None = None


class AttributeValueFacetSchema(BaseSchema):
    """Вариант значения атрибута с количеством товаров"""

    value: str
    choice_id: int | None = None
    count: int


class AttributeFacetSchema(BaseSchema):
    """Фасет по фильтруемому атрибуту: атрибут и доступные значения с количеством"""

    attribute: AttributeSchema
    values: list[AttributeValueFacetSchema] = []


class CatalogFacetsSchema(BaseSchema):
    """Доступные фильтры (фасеты) для текущей выборки товаров"""

    brands: list[FacetCountSchema] = []
    part_types: list[FacetCountSchema] = []
    price: PriceRangeSchema
    attributes: list[AttributeFacetSchema] = []
