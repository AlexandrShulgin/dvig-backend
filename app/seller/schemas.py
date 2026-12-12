from datetime import datetime

from pydantic import Field

from common.schemas import BaseSchema, PointField, PhoneNumberField, WorkingHoursSchema
from pickup.schemas import PickupPointSchema


class SellerDeliveryPricesSchema(BaseSchema):
    cdek_packaging_price: int = Field(ge=0, le=2147483647)
    cdek_terminal_delivery_price: int = Field(ge=0, le=2147483647)
    dellin_packaging_price: int = Field(ge=0, le=2147483647)
    dellin_terminal_delivery_price: int = Field(ge=0, le=2147483647)


class WarehouseMapSchema(BaseSchema):
    """Собственный склад продавца для карты"""

    id: int
    name: str
    warehouse_type: str
    warehouse_type_display: str
    address: str
    location: PointField | None = None
    city_id: int | None = None
    working_hours: list[WorkingHoursSchema] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_warehouse_type_display(obj) -> str:
        return obj.get_warehouse_type_display()

    @staticmethod
    def resolve_city_id(obj) -> int | None:
        return obj.seller_branch.city_id if obj.seller_branch_id else None

    @staticmethod
    def resolve_working_hours(obj) -> list:
        return list(obj.working_hours.all())


class SellerTagSchema(BaseSchema):
    id: int
    name: str
    slug: str


class SellerReviewUpdateInput(BaseSchema):
    rating: int = Field(ge=1, le=5)
    text: str = Field(default='', max_length=2048)


class SellerReviewInput(SellerReviewUpdateInput):
    order_id: int = Field(ge=1)


class ReviewProductSchema(BaseSchema):
    id: int
    name: str
    slug: str
    sku: str
    brand_name: str | None
    images: list[str]

    @staticmethod
    def resolve_brand_name(obj):
        return obj.brand.name if obj.brand_id else None

    @staticmethod
    def resolve_images(obj):
        return [picture.image.url for picture in obj.prefetched_pictures]


class ReviewOrderItemSchema(BaseSchema):
    product: ReviewProductSchema
    quantity: int


class ReviewOrderSchema(BaseSchema):
    """Публичные данные заказа без контактов и условий оплаты покупателя"""

    id: int
    status: str
    created_at: datetime
    items: list[ReviewOrderItemSchema]


class SellerReviewImageSchema(BaseSchema):
    id: int
    url: str
    sort_order: int

    @staticmethod
    def resolve_url(obj) -> str:
        return obj.image.url


class SellerReviewSchema(BaseSchema):
    id: int
    order_id: int
    rating: float
    text: str
    author_name: str
    created_at: datetime
    updated_at: datetime
    order: ReviewOrderSchema
    images: list[SellerReviewImageSchema] = []

    @staticmethod
    def resolve_images(obj) -> list:
        return [image for image in obj.images.all() if image.is_active]

    @staticmethod
    def resolve_author_name(obj) -> str:
        return obj.order.customer.initials or 'Покупатель'


class SellerOwnReviewSchema(SellerReviewSchema):
    is_active: bool


class SellerSchema(BaseSchema):
    id: int
    name: str
    slug: str
    description: str | None = None
    logo: str | None = None
    images: list[str] = []
    phone: PhoneNumberField
    email: str = ''
    legal_address: str
    type: str
    inn: str
    kpp: str | None = None
    ogrn: str | None
    taxation_system: str | None
    vat: int | None
    type_display: str
    taxation_system_display: str
    vat_display: str
    is_vat_payer: bool
    yookassa_available: bool
    tags: list[SellerTagSchema] = []

    # Витринные показатели магазина
    created_at: datetime
    updated_at: datetime
    on_site_display: str = ''  # «сколько на сайте»: меньше месяца / 6 месяцев / 1.5 года
    orders_count: int = 0  # заказов у продавца (кроме отменённых)
    followers_count: int = 0
    rating: float | None = None
    reviews_count: int = 0
    is_online: bool = False  # владелец или сотрудник был в сети за последние 5 минут

    @staticmethod
    def resolve_images(obj) -> list[str]:
        return [image.image.url for image in obj.images.all() if image.is_active]

    @staticmethod
    def resolve_on_site_display(obj) -> str:
        from .services import humanize_time_on_site

        return humanize_time_on_site(obj.created_at)

    @staticmethod
    def resolve_orders_count(obj) -> int:
        # Аннотация из annotate_seller_storefront_stats; fallback — прямой запрос
        count = getattr(obj, 'orders_count', None)
        if count is None:
            from order.models import OrderStatusChoices

            count = obj.orders.exclude(status=OrderStatusChoices.CANCELED).count()
        return count

    @staticmethod
    def resolve_is_online(obj) -> bool:
        return bool(getattr(obj, 'is_online', False))

    @staticmethod
    def resolve_followers_count(obj) -> int:
        count = getattr(obj, 'followers_count', None)
        return count if count is not None else obj.followers.filter(is_active=True).count()

    @staticmethod
    def resolve_tags(obj) -> list:
        return getattr(obj, 'public_tags', obj.tags.filter(is_active=True).order_by('name'))

    @staticmethod
    def resolve_rating(obj) -> float | None:
        rating = getattr(obj, 'rating', None)
        return round(float(rating), 1) if rating is not None else None

    @staticmethod
    def resolve_type_display(obj) -> str:
        return obj.get_type_display()

    @staticmethod
    def resolve_taxation_system_display(obj) -> str:
        return 'Не применяется' if obj.is_individual else obj.get_taxation_system_display()


class SellerOrderStatisticsSchema(BaseSchema):
    completed_orders_count: int = 0
    canceled_orders_count: int = 0
    failed_fulfillment_orders_count: int = 0
    returned_orders_count: int = 0
    returned_units_count: int = 0


class SellerFollowStateSchema(BaseSchema):
    seller_id: int
    is_followed: bool
    followers_count: int


class SellerDetailSchema(SellerSchema):
    """Карточка продавца с точками для карты"""

    own_warehouses: list[WarehouseMapSchema] = []
    network_pickup_points: list[PickupPointSchema] = []
    order_statistics: SellerOrderStatisticsSchema

    @staticmethod
    def resolve_order_statistics(obj) -> dict:
        return {field: getattr(obj, field, 0) for field in SellerOrderStatisticsSchema.model_fields}

    @staticmethod
    def resolve_own_warehouses(obj) -> list:
        return [warehouse for branch in obj.public_branches for warehouse in branch.public_warehouses]

    @staticmethod
    def resolve_network_pickup_points(obj) -> list:
        return [contract.pickup_point for contract in obj.public_pickup_contracts]


class SellerShortSchema(BaseSchema):
    id: int
    name: str
    slug: str
    logo: str | None = None
    yookassa_available: bool


class StoreSchema(BaseSchema):
    """Магазин самовывоза продавца: выбор в чекауте и отрисовка на карте"""

    pickup_price: int = 0
    id: int
    name: str
    address: str
    location: PointField | None = None
    city_id: int | None = None
    seller: SellerShortSchema | None = None
    working_hours: list[WorkingHoursSchema] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_city_id(obj) -> int | None:
        return obj.seller_branch.city_id if obj.seller_branch_id else None

    @staticmethod
    def resolve_seller(obj):
        return obj.seller_branch.seller if obj.seller_branch_id else None

    @staticmethod
    def resolve_working_hours(obj) -> list:
        return list(obj.working_hours.all())
