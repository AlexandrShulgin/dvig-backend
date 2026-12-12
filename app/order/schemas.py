from typing import Literal

from datetime import datetime

from pydantic import Field

from order.models import Order, CARRIER_DELIVERY_METHODS
from common.schemas import BaseSchema, PointField
from catalog.schemas import ProductSummarySchema

from ninja import Schema


class TransportCompanySchema(Schema):
    """Транспортная компания для доставки заказа"""

    code: str
    name: str


class DeliveryMethodSchema(Schema):
    """Способ доставки с обязательными полями чекаута"""

    code: str
    name: str
    requires: list[str] = []
    note: str | None = None


class DeliveryOptionsSchema(Schema):
    """Доступные способы доставки для экрана оформления"""

    methods: list[DeliveryMethodSchema]
    transport_companies: list[TransportCompanySchema]
    stores_count: int | None = None
    pickup_points_count: int | None = None
    carrier_pickup_points_count: int | None = None


class CheckoutInput(Schema):
    """Параметры оформления заказа из корзины"""

    city_id: int
    recipient_name: str | None = Field(default=None, min_length=1, max_length=255)
    recipient_phone: str | None = Field(default=None, min_length=5, max_length=32)
    carrier_pickup_point_id: int | None = None
    requires_online_payment: bool = True
    expected_prices: dict[int, int] | None = None
    expected_total: int | None = Field(default=None, ge=0)
    stock_item_ids: list[int] | None = Field(default=None, min_length=1, max_length=100)
    delivery_method: str

    store_id: int | None = None
    network_pickup_point_id: int | None = None
    transport_company_code: str | None = None
    delivery_address: str | None = None

    comment: str | None = None


class CheckoutOrderSchema(Schema):
    """Краткая информация о созданном заказе"""

    id: int
    number: int
    status: str
    requires_online_payment: bool
    subtotal_snapshot: int
    total_snapshot: int
    delivery_price_snapshot: int
    assembly_price_snapshot: int
    pickup_price_snapshot: int
    delivery_quote_confirmed: bool
    delivery_estimate_snapshot: dict = {}
    reservation_expires_at: datetime | None = None


class DeliveryEstimateItemInput(Schema):
    stock_item_id: int = Field(ge=1)
    quantity: int = Field(ge=1)


class DeliveryEstimateInput(CheckoutInput):
    items: list[DeliveryEstimateItemInput] = Field(default_factory=list, max_length=100)


class CheckoutResultSchema(Schema):
    """Результат оформления: корзина может разбиться на несколько заказов по продавцам"""

    orders: list[CheckoutOrderSchema]


class ChangePickupPointInput(Schema):
    """Явный список заказов одного оформления и новая точка получения"""

    order_ids: list[int] = Field(min_length=1, max_length=100)
    network_pickup_point_id: int | None = None
    carrier_pickup_point_id: int | None = None


class CheckoutPreviewItemSchema(Schema):
    """Позиция корзины в предрасчёте оформления"""

    stock_item_id: int
    product_id: int
    product_name: str
    product: ProductSummarySchema
    quantity: int
    price: int
    old_price: int | None = None
    unit_discount: int = 0
    line_subtotal: int
    line_discount: int = 0
    line_total: int
    available_qty: int
    is_available: bool


class CheckoutPreviewGroupSchema(Schema):
    """Будущий заказ одного продавца"""

    seller_id: int
    seller_name: str
    items: list[CheckoutPreviewItemSchema]
    subtotal: int
    discount: int = 0
    total: int
    is_available: bool
    packaging_price: int = 0
    terminal_delivery_price: int = 0
    pickup_price: int = 0


class CheckoutPreviewSchema(Schema):
    """Предрасчёт товаров и стоимости выбранного способа получения"""

    groups: list[CheckoutPreviewGroupSchema]
    subtotal: int
    discount: int = 0
    pickup_price: int | None = None
    packaging_price: int = 0
    terminal_delivery_price: int = 0
    destination_validated: bool = False
    delivery_price: int | None = None
    delivery_price_type: Literal['fixed', 'carrier_tariff'] | None = None
    total: int
    can_checkout: bool = False
    warnings: list[str] = []


class OrderCancelInput(Schema):
    """Параметры отмены заказа покупателем"""

    reason: str | None = Field(default=None, max_length=255)


# ---------------------------------------------------------------------------
# Просмотр заказов клиентом
# ---------------------------------------------------------------------------


class OrderCitySchema(Schema):
    """Город заказа"""

    id: int
    name: str


class OrderItemProductSchema(Schema):
    """Краткая карточка товара внутри позиции заказа"""

    id: int
    name: str
    sku: str
    slug: str
    brand_name: str | None = None
    images: list[str] = []
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_brand_name(obj) -> str | None:
        return obj.brand.name if obj.brand_id else None

    @staticmethod
    def resolve_images(obj) -> list[str]:
        pictures = getattr(obj, 'prefetched_pictures', None) or []
        return [picture.image.url for picture in pictures]


class OrderItemSchema(Schema):
    """Позиция заказа"""

    id: int
    product: OrderItemProductSchema
    quantity: int
    status: str
    status_label: str
    price: int | None = None
    retail_price_snapshot: int | None = None
    discount_snapshot: int = 0
    line_total: int = 0

    @staticmethod
    def resolve_line_total(obj) -> int:
        return obj.line_total

    @staticmethod
    def resolve_status_label(obj) -> str:
        return obj.get_status_display()

    @staticmethod
    def resolve_price(obj) -> int | None:
        return obj.unit_price_after_discount


class OrderPaymentSchema(Schema):
    """Платёж заказа (последний по дате)"""

    id: int
    status: str
    payment_type: str
    provider: str
    amount: int
    paid_amount: int
    refunded_amount: int
    refunds: list[dict] = []
    confirmation_url: str | None = None

    @staticmethod
    def resolve_confirmation_url(obj) -> str | None:
        # Для ЮKassa external_reference хранит ссылку на оплату
        return obj.external_reference or None

    @staticmethod
    def resolve_refunds(obj):
        return list(obj.refunds.values('id', 'amount', 'status'))


class OrderStoreSchema(Schema):
    """Магазин самовывоза продавца"""

    id: int
    name: str
    address: str
    created_at: datetime
    updated_at: datetime


class OrderPickupPointSchema(Schema):
    """Сетевой ПВЗ"""

    id: int
    name: str
    address: str
    phone: str = ''


def _order_delivery_address(order: Order) -> str | None:
    if order.delivery_method in CARRIER_DELIVERY_METHODS:
        address = order.delivery_destination_snapshot.get('address') or order.delivery_address
        if address:
            return address
        return order.carrier_pickup_point.address if order.carrier_pickup_point_id else None
    if order.store_id:
        return order.store.address
    if order.network_pickup_point_id:
        return order.network_pickup_point.address
    return order.delivery_address


class OrderListSchema(Schema):
    """Заказ в списке «мои заказы»"""

    id: int
    number: int
    status: str
    status_label: str
    city: OrderCitySchema
    delivery_method: str
    delivery_method_label: str
    delivery_address: str | None = None
    subtotal_snapshot: int
    delivery_price_snapshot: int
    assembly_price_snapshot: int
    pickup_price_snapshot: int
    total_snapshot: int
    created_at: datetime
    items: list[OrderItemSchema] = []
    items_count: int = 0
    payment_status: str = 'unpaid'

    @staticmethod
    def resolve_items_count(obj) -> int:
        count = getattr(obj, 'items_count', None)
        return count if count is not None else obj.items.count()

    @staticmethod
    def resolve_payment_status(obj) -> str:
        payments = list(obj.payments.all())
        return payments[0].status if payments else 'unpaid'

    @staticmethod
    def resolve_status_label(obj) -> str:
        return obj.get_status_display()

    @staticmethod
    def resolve_delivery_method_label(obj) -> str:
        return obj.get_delivery_method_display()

    @staticmethod
    def resolve_delivery_address(obj) -> str | None:
        return _order_delivery_address(obj)

    @staticmethod
    def resolve_items(obj) -> list:
        return list(obj.items.all())


class OrderListPageSchema(Schema):
    """Страница списка заказов с курсорной пагинацией"""

    results: list[OrderListSchema] = []
    next: str | None = None
    previous: str | None = None


class OrderDetailSchema(BaseSchema):
    """Детали заказа для клиента"""

    id: int
    recipient_name: str
    recipient_phone: str
    carrier_pickup_point_id: int | None = None
    delivery_destination_snapshot: dict = {}
    delivery_estimate_snapshot: dict = {}
    delivery_quote_confirmed: bool
    reservation_expires_at: datetime | None = None
    tariff_code: int | None = None
    number: int
    status: str
    status_label: str
    city: OrderCitySchema
    delivery_method: str
    delivery_method_label: str
    store: OrderStoreSchema | None = None
    network_pickup_point: OrderPickupPointSchema | None = None
    transport_company_code: str | None = None
    tracking_number: str | None = None
    delivery_address: str | None = None
    location: PointField = None
    subtotal_snapshot: int
    discount_snapshot: int
    delivery_price_snapshot: int
    assembly_price_snapshot: int
    pickup_price_snapshot: int
    total_snapshot: int
    comment: str | None = None
    created_at: datetime
    confirmed_at: datetime | None = None
    canceled_at: datetime | None = None
    items: list[OrderItemSchema] = []
    payment: OrderPaymentSchema | None = None

    @staticmethod
    def resolve_items(obj) -> list:
        return list(obj.items.all())

    @staticmethod
    def resolve_discount_snapshot(obj) -> int:
        return sum(item.discount_snapshot * item.quantity for item in obj.items.all() if item.status != 'rejected')

    @staticmethod
    def resolve_payment(obj):
        payments = list(obj.payments.all())
        return payments[0] if payments else None

    @staticmethod
    def resolve_status_label(obj) -> str:
        return obj.get_status_display()

    @staticmethod
    def resolve_delivery_method_label(obj) -> str:
        return obj.get_delivery_method_display()

    @staticmethod
    def resolve_delivery_address(obj) -> str | None:
        return _order_delivery_address(obj)

    @staticmethod
    def resolve_location(obj):
        if obj.delivery_method == 'transport_company':
            return obj.carrier_pickup_point.location if obj.carrier_pickup_point_id else None
        if obj.delivery_method == 'pickup_point' and obj.store_id:
            return obj.store.location
        if obj.delivery_method == 'network_pickup_point' and obj.network_pickup_point_id:
            return obj.network_pickup_point.location
        return None
