from uuid import UUID
from datetime import date, datetime

from django.contrib.auth import get_user_model

from pydantic import Field, field_validator

from geo.schemas import CityShortSchema
from order.schemas import OrderListSchema
from common.schemas import BaseSchema, PhoneNumberField
from seller.schemas import SellerShortSchema
from catalog.schemas import (
    BrandSchema,
    PartTypeSchema,
    ProductOemSchema,
    CategoryShortSchema,
    ProductSummarySchema,
    ProductListItemSchema,
    ProductStockWarehouseSchema,
)
from order.receiving_schemas import ReceivingDetailSchema


User = get_user_model()


class CheckUniqueInput(BaseSchema):
    email: str | None = None
    phone: str | None = None
    username: str | None = None


class CheckUniqueOutput(BaseSchema):
    email_available: bool | None = None
    phone_available: bool | None = None
    username_available: bool | None = None


class UserUpdateSchema(BaseSchema):
    """Схема обновления данных текущего пользователя"""

    last_name: str | None = Field(default=None, min_length=2, max_length=64)
    first_name: str | None = Field(default=None, min_length=2, max_length=64)

    middle_name: str | None = Field(default=None, max_length=64)

    gender: int | None = None
    birthday: date | None = None

    city_id: int | None = Field(default=None, ge=1)

    @field_validator('gender')
    @classmethod
    def validate_gender(cls, value):
        if value is not None and value not in User.Gender.values:
            raise ValueError('Некорректный пол')

        return value

    @field_validator('last_name', 'first_name', mode='before')
    @classmethod
    def normalize_required_name(cls, value):
        if value is None:
            return None

        value = str(value).strip()
        if not value:
            raise ValueError('Поле не может быть пустым')

        return value

    @field_validator('middle_name', mode='before')
    @classmethod
    def normalize_middle_name(cls, value):
        if value is None:
            return None

        return str(value).strip() or None


class UserSchema(BaseSchema):
    """Полная схема с данными пользователя"""

    id: int

    username: str
    last_name: str
    first_name: str
    middle_name: str | None
    initials: str
    full_name: str
    phone: PhoneNumberField
    email: str | None
    avatar: str | None
    gender: int | None
    birthday: date | None

    city: CityShortSchema | None

    last_login: datetime | None
    last_activity: datetime | None
    date_joined: datetime

    is_active: bool
    is_staff: bool
    is_superuser: bool

    @staticmethod
    def resolve_initials(obj) -> str:
        return obj.initials

    @staticmethod
    def resolve_full_name(obj) -> str:
        return obj.full_name


class UserShortSchema(BaseSchema):
    """Короткая схема с данными пользователя"""

    id: int

    last_name: str
    first_name: str
    middle_name: str | None
    initials: str
    full_name: str
    avatar: str | None
    gender: int | None

    city: CityShortSchema | None

    last_activity: datetime | None
    date_joined: datetime

    is_active: bool
    is_staff: bool

    @staticmethod
    def resolve_initials(obj) -> str:
        return obj.initials

    @staticmethod
    def resolve_full_name(obj) -> str:
        return obj.full_name


class DashboardCountersSchema(BaseSchema):
    cart_items: int
    favorite_products: int
    favorite_sellers: int
    orders: int
    active_orders: int
    purchased_products: int


class PurchasedProductSchema(ProductSummarySchema):
    last_purchased_at: datetime | None = None
    is_available: bool = False

    @staticmethod
    def resolve_is_available(obj) -> bool:
        return obj.is_active and obj.seller.is_active and obj.in_stock


class UserDashboardSchema(BaseSchema):
    counters: DashboardCountersSchema
    active_order: OrderListSchema | None = None
    purchased_products: list[PurchasedProductSchema] = []


class ShoppingProductSchema(ProductOemSchema):
    id: int
    seller: SellerShortSchema
    brand: BrandSchema | None = None
    category: CategoryShortSchema
    part_type: PartTypeSchema
    sku: str
    name: str
    slug: str
    description: str | None = None
    is_original: bool | None = None
    is_discounted: bool | None = None
    min_price: int | None = None
    images: list[str] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_images(obj) -> list[str]:
        pictures = getattr(obj, 'prefetched_pictures', None) or []
        return [picture.image.url for picture in pictures]


class ShoppingStockItemSchema(BaseSchema):
    id: int
    product: ShoppingProductSchema
    warehouse: ProductStockWarehouseSchema
    available_qty: int
    price: int | None = None
    old_price: int | None = None
    created_at: datetime
    updated_at: datetime


class CartItemInput(BaseSchema):
    stock_item_id: int = Field(ge=1)
    quantity: int = Field(default=1, ge=1)


class CartItemQuantityInput(BaseSchema):
    quantity: int = Field(ge=1)


class CartItemsInput(BaseSchema):
    items: list[CartItemInput] = Field(min_length=1, max_length=100)


class CartItemSchema(BaseSchema):
    id: int
    stock_item: ShoppingStockItemSchema
    quantity: int
    available_qty: int
    is_available: bool
    receiving_methods: list[str] = []
    receiving_details: list[ReceivingDetailSchema] = []
    unit_discount: int = 0
    line_subtotal: int = 0
    line_discount: int = 0
    line_total: int = 0
    created_at: datetime
    updated_at: datetime


class CartSellerGroupSchema(BaseSchema):
    seller: SellerShortSchema
    items: list[CartItemSchema] = []
    items_count: int = 0
    total_quantity: int = 0
    subtotal: int = 0
    discount: int = 0
    total: int = 0
    is_available: bool = True


class CartSchema(BaseSchema):
    items: list[CartItemSchema] = []
    groups: list[CartSellerGroupSchema] = []
    items_count: int = 0
    total_quantity: int = 0
    unavailable_items_count: int = 0
    subtotal: int = 0
    discount: int = 0
    total: int = 0
    can_checkout: bool = False
    warnings: list[str] = []


class SharedCartSchema(BaseSchema):
    token: UUID
    expires_at: datetime
    cart: CartSchema


class FavoriteItemInput(BaseSchema):
    product_id: int = Field(ge=1)


class FavoriteItemSchema(BaseSchema):
    id: int
    product: ShoppingProductSchema
    is_available: bool
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_is_available(obj) -> bool:
        return obj.product.is_active and obj.product.seller.is_active and obj.product.in_stock


class FavoritesSchema(BaseSchema):
    items: list[FavoriteItemSchema] = []
    items_count: int = 0
    page: int = 1
    page_size: int = 20
    pages_count: int = 0


class FavoriteSellerInput(BaseSchema):
    seller_id: int = Field(ge=1)


class FavoriteSellerValueSchema(BaseSchema):
    id: int
    name: str
    slug: str
    description: str | None = None
    logo: str | None = None


class FavoriteSellerSchema(BaseSchema):
    id: int
    seller: FavoriteSellerValueSchema
    is_available: bool
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_is_available(obj) -> bool:
        return obj.seller.is_active


class FavoriteSellersSchema(BaseSchema):
    items: list[FavoriteSellerSchema] = []
    items_count: int = 0
    page: int = 1
    page_size: int = 20
    pages_count: int = 0


class RecentlyViewedSchema(BaseSchema):
    items: list[ProductListItemSchema] = []
    items_count: int = 0
