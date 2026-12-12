"""Схемы запросов и ответов для чат-API."""

from typing import Literal

from datetime import datetime

from pydantic import Field

from seller.schemas import SellerShortSchema
from catalog.schemas import ProductSummarySchema

from ninja import Schema


# ---------------------------------------------------------------------------
# Входящие схемы
# ---------------------------------------------------------------------------


class CreateRoomInput(Schema):
    """Параметры создания или получения диалога.

    seller_id — явный продавец. Если задан order_id, продавец берётся из заказа
    автоматически (маркетплейс-семантика); seller_id в этом случае игнорируется.
    Для support/ai-комнат seller_id не нужен.
    """

    seller_id: int | None = None
    order_id: int | None = None
    product_id: int | None = None
    room_type: str = 'seller_customer'


class SendMessageInput(Schema):
    """Тело запроса на отправку сообщения."""

    text: str = Field(max_length=10_000)
    reply_to_id: int | None = None


class SendAttachmentMessageInput(Schema):
    """Текст и цитата сообщения с обязательным вложением"""

    text: str = Field(default='', max_length=10_000)
    reply_to_id: int | None = None


class SetChatRoomPinsInput(Schema):
    """Полный список закреплённых комнат в нужном порядке, максимум 10 ID"""

    room_ids: list[int] = Field(
        description='Полный список ID закреплённых комнат в порядке отображения; пустой список снимает все закрепления',
        examples=[[123456789, 987654321]],
    )


# ---------------------------------------------------------------------------
# Исходящие схемы
# ---------------------------------------------------------------------------


class ChatAttachmentSchema(Schema):
    """Вложение к сообщению."""

    id: int
    attachment_type: str
    original_name: str
    file_size: int
    mime_type: str
    url: str
    created_at: datetime


class ChatMessageQuoteSchema(Schema):
    """Короткая цитата исходного сообщения"""

    id: int
    sender_id: int | None
    sender_name: str | None
    text: str


class ChatReadPositionsSchema(Schema):
    customer: int = 0
    seller: int = 0


class ChatMessageSchema(Schema):
    """Сообщение чата."""

    id: int
    room_id: int
    sender_id: int | None
    sender_name: str | None
    sender_role: str
    text: str
    position: int
    kind: Literal['user', 'system']
    message_type: str = ''
    event_type: str = ''
    order_id: int | None = None
    created_at: datetime
    reply_to: ChatMessageQuoteSchema | None = None
    attachments: list[ChatAttachmentSchema] = []


class ChatSupportRequestSchema(Schema):
    """Текущее обращение поддержки в комнате"""

    id: int
    status: str
    requested_by_id: int
    assignee_id: int | None
    assignee_name: str | None
    created_at: datetime
    taken_at: datetime | None
    closed_at: datetime | None


class ChatProductSummarySchema(ProductSummarySchema):
    """Карточка товара в комнате чата с данными для фронтенда"""

    price: int | None = None
    seller: SellerShortSchema


class ChatRoomSchema(Schema):
    """Краткая информация о комнате."""

    id: int
    room_type: str
    status: str
    seller_id: int | None
    customer_id: int
    order_id: int | None
    product_id: int | None
    product: ChatProductSummarySchema | None = None
    last_message: ChatMessageSchema | None = None
    last_message_at: datetime | None
    created_at: datetime
    read_positions: ChatReadPositionsSchema
    unread_count: int = 0
    pin_position: int | None = None
    support_request: ChatSupportRequestSchema | None = None


class ChatRoomPinSchema(Schema):
    """Закреплённая комната и её позиция от 0 до 9"""

    room_id: int
    sort_order: int


class PaginatedMessagesSchema(Schema):
    """Пагинированный список сообщений."""

    results: list[ChatMessageSchema]
    read_positions: ChatReadPositionsSchema
    count: int
    has_next: bool
    next_before_id: int | None = None


class AttachmentUploadSchema(Schema):
    """Результат загрузки вложения."""

    id: int
    message_id: int
    attachment_type: str
    original_name: str
    file_size: int
    mime_type: str
    url: str
