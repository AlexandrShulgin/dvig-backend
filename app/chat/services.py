"""Сервисный слой чатов.

Все доменные операции с чатами — только здесь:

- `get_or_create_room` — получить или создать открытый диалог;
- `set_room_pins` — сохранить персональный порядок закреплённых диалогов;
- `request_support` / `take_support_request` / `close_support_request` — обращение поддержки;
- `create_room` — явное создание room;
- `send_message` — отправить сообщение, push через WebSocket, уведомление в Telegram/webpush;
- `attach_file` — прикрепить файл к сообщению (с проверкой типа и размера);
- `send_system_message` — системное уведомление (info/warn/error/success) внутри room;
- `mark_room_read` — отметить все непрочитанные сообщения прочитанными;
- `get_unread_count` — количество непрочитанных сообщений в room(s);
- `assert_room_member` — проверка прав доступа (PermissionError при нарушении).

Связь с заказом:
  При создании room через order — seller автоматически берётся из order.seller.
  Для support/ai комнат seller = None.
"""

import logging

import re

from io import BytesIO
from html import escape
from pathlib import PurePosixPath

from django.db import transaction
from django.utils import timezone
from django.db.models import F, Q
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile

from PIL import Image, ImageOps, UnidentifiedImageError
from constance import config
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from common.fields import get_max_upload_image_pixels

from .models import (
    ChatRoom,
    ChatMessage,
    ChatRoomPin,
    ChatAttachment,
    ChatSupportRequest,
    ChatRoomTypeChoices,
    ChatRoomStatusChoices,
    ChatMessageKindChoices,
    ChatMessageEventChoices,
    ChatAttachmentTypeChoices,
    get_attachment_extensions,
    ChatSystemMessageTypeChoices,
    ChatSupportRequestStatusChoices,
)
from .serialization import serialize_message


User = get_user_model()
logger = logging.getLogger(__name__)

CHAT_MESSAGE_BLOCKED_TEXT = (
    'Сообщение не отправлено. Для безопасности не указывайте контактные данные и сторонние мессенджеры'
)

EMAIL_RE = re.compile(r'(?i)(?<![\w.-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
PHONE_RE = re.compile(r'(?<!\d)(?:(?:\+?7|8)(?:[\s().-]*\d){10}|\+\d(?:[\s().-]*\d){9,14})(?!\d)')
MESSENGER_RE = re.compile(
    r'(?i)(?:\b(?:telegram|телеграм+|whatsapp|ватсап|вотсап|viber|вайбер|signal|wechat|вичат)\b'
    r'|(?:t|telegram)\.me/|wa\.me/|api\.whatsapp\.com/|@[a-zа-яё0-9_.]{3,})'
)


class ChatRoomDailyLimitError(ValueError):
    """Пользователь исчерпал дневной лимит создания комнат"""


class ChatMessageBlockedError(ValueError):
    """Сообщение содержит запрещённые контактные данные"""


# ---------------------------------------------------------------------------
# Права доступа
# ---------------------------------------------------------------------------


def is_seller_representative(room: ChatRoom, user) -> bool:
    """Проверяет принадлежность пользователя к стороне продавца"""

    if not room.seller_id:
        return False

    # Продавец: владелец или активный сотрудник
    from seller.models import SellerMembership

    return (
        room.seller.owner_id == user.pk
        or SellerMembership.objects.filter(
            seller_id=room.seller_id,
            user=user,
            status='active',
            is_active=True,
        ).exists()
    )


def is_conversation_party(room: ChatRoom, user) -> bool:
    """Проверяет, является ли пользователь покупателем или представителем продавца"""

    return room.customer_id == user.pk or is_seller_representative(room, user)


def is_room_member(room: ChatRoom, user) -> bool:
    """Возвращает True, если user является участником room"""

    return user.is_staff or user.is_superuser or is_conversation_party(room, user)


def assert_room_member(room: ChatRoom, user) -> None:
    """Бросает PermissionError, если user не является участником room."""
    if not room.is_active or not is_room_member(room, user):
        raise PermissionError(f'Пользователь {user} не является участником комнаты #{room.pk}')


def get_user_display_name(user) -> str:
    """Возвращает понятное имя отправителя для клиента чата"""

    return user.get_full_name() or user.username


def get_sender_role(*, room: ChatRoom, sender) -> str:
    """Возвращает роль отправителя сообщения в конкретной комнате"""

    if sender.pk == room.customer_id:
        return 'customer'
    if is_seller_representative(room, sender):
        return 'seller'
    if sender.is_staff or sender.is_superuser:
        return 'support'
    return 'unknown'


def set_room_pins(*, user, room_ids: list[int]) -> list[ChatRoomPin]:
    """Сохраняет полный упорядоченный список закреплённых комнат пользователя"""

    pinned_rooms_limit = config.CHAT_PINNED_ROOMS_LIMIT
    if len(room_ids) > pinned_rooms_limit:
        raise ValueError(f'Можно закрепить не более {pinned_rooms_limit} чатов')
    if len(room_ids) != len(set(room_ids)):
        raise ValueError('Список закреплённых чатов содержит дубликаты')

    rooms = ChatRoom.objects.filter(is_active=True).select_related('seller').in_bulk(room_ids)
    if len(rooms) != len(room_ids) or any(not is_room_member(rooms[room_id], user) for room_id in room_ids):
        raise PermissionError('Одна или несколько комнат не найдены или недоступны')

    with transaction.atomic():
        User.objects.select_for_update().only('pk').get(pk=user.pk)
        ChatRoomPin.objects.filter(user=user, is_active=True).update(is_active=False, updated_at=timezone.now())

        for sort_order, room_id in enumerate(room_ids):
            ChatRoomPin.objects.update_or_create(
                user=user,
                room_id=room_id,
                defaults={'sort_order': sort_order, 'is_active': True},
            )

    return list(ChatRoomPin.objects.filter(user=user, is_active=True).order_by('sort_order'))


# ---------------------------------------------------------------------------
# Обращения поддержки
# ---------------------------------------------------------------------------


def get_active_support_request(room: ChatRoom) -> ChatSupportRequest | None:
    """Возвращает незакрытое обращение поддержки для комнаты"""

    return (
        ChatSupportRequest.objects.select_related('requested_by', 'assignee')
        .filter(
            room=room,
            status__in=(
                ChatSupportRequestStatusChoices.REQUESTED,
                ChatSupportRequestStatusChoices.IN_PROGRESS,
            ),
        )
        .first()
    )


def request_support(*, room: ChatRoom, requested_by) -> tuple[ChatSupportRequest, bool]:
    """Создаёт обращение поддержки от покупателя или представителя продавца"""

    if room.room_type != ChatRoomTypeChoices.SELLER_CUSTOMER:
        raise ValueError('Позвать поддержку можно только в диалоге покупателя с продавцом')
    if not is_conversation_party(room, requested_by):
        raise PermissionError('Только покупатель или представитель продавца может позвать поддержку')

    with transaction.atomic():
        locked_room = ChatRoom.objects.select_for_update().get(pk=room.pk)
        support_request = get_active_support_request(locked_room)
        if support_request is not None:
            return support_request, False
        support_request = ChatSupportRequest.objects.create(room=locked_room, requested_by=requested_by)

    send_system_message(
        room=room,
        message_type=ChatSystemMessageTypeChoices.WARN,
        text='Участник диалога позвал сотрудника поддержки',
    )
    _notify_support_staff_new_request(support_request=support_request)
    return support_request, True


def take_support_request(*, room: ChatRoom, assignee) -> tuple[ChatSupportRequest, bool]:
    """Закрепляет ожидающее обращение за текущим сотрудником поддержки"""

    if not assignee.is_staff:
        raise PermissionError('Взять обращение может только сотрудник поддержки')

    with transaction.atomic():
        support_request = (
            ChatSupportRequest.objects.select_for_update()
            .filter(
                room=room,
                status__in=(
                    ChatSupportRequestStatusChoices.REQUESTED,
                    ChatSupportRequestStatusChoices.IN_PROGRESS,
                ),
            )
            .first()
        )
        if support_request is None:
            raise ValueError('В этой комнате нет активного обращения поддержки')
        if support_request.status == ChatSupportRequestStatusChoices.IN_PROGRESS:
            if support_request.assignee_id == assignee.pk:
                return support_request, False
            raise PermissionError('Обращение уже взял другой сотрудник поддержки')

        support_request.status = ChatSupportRequestStatusChoices.IN_PROGRESS
        support_request.assignee = assignee
        support_request.taken_at = timezone.now()
        support_request.save(update_fields=['status', 'assignee', 'taken_at', 'updated_at'])

    send_system_message(
        room=room,
        message_type=ChatSystemMessageTypeChoices.INFO,
        text=f'К диалогу подключился сотрудник поддержки {get_user_display_name(assignee)}',
    )
    return support_request, True


def close_support_request(*, room: ChatRoom, closed_by) -> tuple[ChatSupportRequest, bool]:
    """Закрывает активное обращение назначенным сотрудником или суперпользователем"""

    if not closed_by.is_staff:
        raise PermissionError('Закрыть обращение может только сотрудник поддержки')

    with transaction.atomic():
        support_request = (
            ChatSupportRequest.objects.select_for_update()
            .filter(
                room=room,
                status__in=(
                    ChatSupportRequestStatusChoices.REQUESTED,
                    ChatSupportRequestStatusChoices.IN_PROGRESS,
                ),
            )
            .first()
        )
        if support_request is None:
            raise ValueError('В этой комнате нет активного обращения поддержки')
        if support_request.assignee_id != closed_by.pk and not closed_by.is_superuser:
            raise PermissionError('Закрыть обращение может назначенный сотрудник поддержки')

        support_request.status = ChatSupportRequestStatusChoices.CLOSED
        support_request.closed_by = closed_by
        support_request.closed_at = timezone.now()
        support_request.save(update_fields=['status', 'closed_by', 'closed_at', 'updated_at'])

    send_system_message(
        room=room,
        message_type=ChatSystemMessageTypeChoices.SUCCESS,
        text='Сотрудник поддержки закрыл обращение',
    )
    return support_request, True


# ---------------------------------------------------------------------------
# Создание / получение комнаты
# ---------------------------------------------------------------------------


def _resolve_seller(order, seller, seller_id: int | None):
    """Определяет продавца: из заказа, из объекта или по id."""
    if order is not None:
        # Для маркетплейса: берём продавца из заказа, игнорируем явно переданного
        return order.seller_id
    if seller is not None:
        return seller.pk
    return seller_id


def _daily_rooms_count(customer) -> int:
    """Считает созданные пользователем комнаты с начала локального дня"""

    day_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    return ChatRoom.objects.filter(customer=customer, created_at__gte=day_start).count()


def _enforce_daily_room_limit(customer) -> None:
    """Запрещает создание комнаты после исчерпания дневного лимита"""

    daily_rooms_limit = config.CHAT_DAILY_CREATED_ROOMS_LIMIT
    if _daily_rooms_count(customer) >= daily_rooms_limit:
        raise ChatRoomDailyLimitError(f'Можно создать не более {daily_rooms_limit} чатов в день')


def get_or_create_room(
    *,
    customer,
    seller=None,
    seller_id: int | None = None,
    order=None,
    order_id: int | None = None,
    product=None,
    product_id: int | None = None,
    room_type: str = ChatRoomTypeChoices.SELLER_CUSTOMER,
) -> tuple[ChatRoom, bool]:
    """Возвращает открытую комнату для комбинации участников или создаёт новую.

    Для seller_customer: если задан order — продавец берётся из order.seller
    (маркетплейс-семантика: чат принадлежит паре клиент+продавец конкретного заказа).
    Для support/ai: seller оставляем null.

    Уникальность обеспечивается через select_for_update + get_or_create.
    """
    _order_id = order.pk if order is not None else order_id
    _product_id = product.pk if product is not None else product_id

    # Явно переданный продавец (из объекта или id), если он есть
    explicit_seller_id = _resolve_seller(None, seller, seller_id)

    _seller_id = None

    # Заказ: проверяем владение и берём продавца из заказа (маркетплейс-семантика)
    if _order_id is not None:
        order_obj = order
        if order_obj is None:
            from order.models import Order as OrderModel

            order_obj = OrderModel.objects.filter(pk=_order_id).only('id', 'seller_id', 'customer_id').first()
            if order_obj is None:
                raise ValueError('Заказ не найден')
        if order_obj.customer_id != customer.pk:
            raise PermissionError('Заказ принадлежит другому пользователю')
        _seller_id = order_obj.seller_id

    # Товар: продавца берём из товара, проверяя совпадение с заказом и явным продавцом
    if _product_id is not None:
        product_obj = product
        if product_obj is None:
            from catalog.models import Product as ProductModel

            product_obj = ProductModel.objects.filter(pk=_product_id, is_active=True).only('id', 'seller_id').first()
            if product_obj is None:
                raise ValueError('Товар не найден')
        product_seller_id = product_obj.seller_id
        if _seller_id is not None and _seller_id != product_seller_id:
            raise ValueError('Товар не относится к продавцу заказа')
        if explicit_seller_id is not None and explicit_seller_id != product_seller_id:
            raise ValueError('Товар не относится к продавцу диалога')
        _seller_id = product_seller_id

    # Явно переданный продавец, если он не определён заказом или товаром
    if _seller_id is None and room_type == ChatRoomTypeChoices.SELLER_CUSTOMER:
        _seller_id = explicit_seller_id

    # support / ai — диалоги без продавца
    if room_type in {ChatRoomTypeChoices.SUPPORT, ChatRoomTypeChoices.AI}:
        _seller_id = None

    if room_type == ChatRoomTypeChoices.SELLER_CUSTOMER and _seller_id is None:
        raise ValueError('Для диалога с продавцом укажите продавца, товар или заказ')

    with transaction.atomic():
        User.objects.select_for_update().only('pk').get(pk=customer.pk)
        lookup = {
            'customer': customer,
            'seller_id': _seller_id,
            'order_id': _order_id,
            'product_id': _product_id,
            'room_type': room_type,
            'status': ChatRoomStatusChoices.OPEN,
            'is_active': True,
        }
        existing = (
            ChatRoom.objects.filter(customer=customer, order_id=_order_id).first()
            if _order_id is not None
            else ChatRoom.objects.filter(**lookup).first()
        )
        if existing:
            return existing, False

        _enforce_daily_room_limit(customer)

        room = ChatRoom.objects.create(**lookup)
        return room, True


def ensure_order_room(*, order) -> ChatRoom:
    """Привязывает заказ к одному чату и добавляет сообщение об оформлении"""

    with transaction.atomic():
        User.objects.select_for_update().only('pk').get(pk=order.customer_id)
        room = ChatRoom.objects.filter(order=order).first()
        if room:
            return room
        room = (
            ChatRoom.objects.select_for_update()
            .filter(
                customer_id=order.customer_id,
                seller_id=order.seller_id,
                room_type=ChatRoomTypeChoices.SELLER_CUSTOMER,
                status=ChatRoomStatusChoices.OPEN,
                is_active=True,
                order__isnull=True,
                product_id__in=order.items.values('product_id'),
                messages__kind=ChatMessageKindChoices.USER,
            )
            .order_by(F('last_message_at').desc(nulls_last=True), '-id')
            .first()
        )
        if room:
            room.order = order
            room.save(update_fields=['order', 'updated_at'])
        else:
            room = ChatRoom.objects.create(
                customer_id=order.customer_id,
                seller_id=order.seller_id,
                order=order,
                room_type=ChatRoomTypeChoices.SELLER_CUSTOMER,
                status=ChatRoomStatusChoices.OPEN,
            )
        send_system_message(
            room=room,
            message_type=ChatSystemMessageTypeChoices.SUCCESS,
            text=f'Заказ №{order.number} оформлен',
            event_type=ChatMessageEventChoices.ORDER_CREATED,
        )
        return room


def delete_room(*, room: ChatRoom, deleted_by) -> bool:
    """Мягко удаляет комнату для всех участников, повторный запрос не создаёт новое событие"""

    with transaction.atomic():
        locked_room = ChatRoom.objects.select_for_update().get(pk=room.pk)
        if not is_room_member(locked_room, deleted_by):
            raise PermissionError('Удалить диалог может только его участник')
        if not locked_room.is_active:
            return False
        locked_room.is_active = False
        locked_room.save(update_fields=['is_active', 'updated_at'], deleted_by=deleted_by)
    room.is_active = False
    return True


def create_room(
    *,
    customer,
    seller=None,
    seller_id: int | None = None,
    order=None,
    order_id: int | None = None,
    product=None,
    product_id: int | None = None,
    room_type: str = ChatRoomTypeChoices.SELLER_CUSTOMER,
) -> ChatRoom:
    """Создаёт новую комнату без проверки на дубли. Для get-or-create — `get_or_create_room`."""
    _order_id = order.pk if order is not None else order_id
    _product_id = product.pk if product is not None else product_id

    _seller_id = order.seller_id if _order_id and order is not None else _resolve_seller(None, seller, seller_id)

    with transaction.atomic():
        User.objects.select_for_update().only('pk').get(pk=customer.pk)
        _enforce_daily_room_limit(customer)
        return ChatRoom.objects.create(
            customer=customer,
            seller_id=_seller_id,
            order_id=_order_id,
            product_id=_product_id,
            room_type=room_type,
            status=ChatRoomStatusChoices.OPEN,
        )


# ---------------------------------------------------------------------------
# Отправка сообщений
# ---------------------------------------------------------------------------


def validate_message_text(text: str, *, allow_empty: bool = False) -> str:
    """Нормализует текст и блокирует передачу контактов вне платформы"""

    normalized = (text or '').strip()
    if not normalized and not allow_empty:
        raise ValueError('Текст сообщения не может быть пустым')
    if normalized and any(pattern.search(normalized) for pattern in (EMAIL_RE, PHONE_RE, MESSENGER_RE)):
        raise ChatMessageBlockedError(CHAT_MESSAGE_BLOCKED_TEXT)
    return normalized


def _get_reply_to(*, room: ChatRoom, reply_to_id: int | None) -> ChatMessage | None:
    if reply_to_id is None:
        return None
    reply_to = (
        ChatMessage.objects.select_related('sender')
        .filter(pk=reply_to_id, room=room, kind=ChatMessageKindChoices.USER)
        .first()
    )
    if reply_to is None:
        raise ValueError('Сообщение для ответа не найдено в этой комнате')
    return reply_to


def _assert_can_send(*, room: ChatRoom, sender) -> None:
    assert_room_member(room, sender)
    if room.room_type != ChatRoomTypeChoices.SELLER_CUSTOMER or get_sender_role(room=room, sender=sender) != 'support':
        return

    support_request = get_active_support_request(room)
    if (
        support_request is None
        or support_request.status != ChatSupportRequestStatusChoices.IN_PROGRESS
        or support_request.assignee_id != sender.pk
    ):
        raise PermissionError('Сначала возьмите активное обращение поддержки в работу')


def _notify_message_sent(*, room: ChatRoom, message: ChatMessage) -> None:
    room.last_message_at = message.created_at

    try:
        _push_message_to_websocket(room=room, message=message)
    except Exception:
        logger.exception('Ошибка при WebSocket push для room #%s', room.pk)

    if message.sender_id == room.customer_id:
        try:
            _notify_seller_telegram(room=room, message=message)
        except Exception:
            logger.exception('Ошибка при отправке Telegram-уведомления для room #%s', room.pk)

    try:
        _notify_incoming_webpush(room=room, message=message)
    except Exception:
        logger.exception('Ошибка при webpush-уведомлении для room #%s', room.pk)


def _attachment_data(*, file, original_name: str, mime_type: str) -> tuple[str, int]:
    ext = PurePosixPath(original_name).suffix.lstrip('.').lower()
    allowed_extensions = get_attachment_extensions()
    if ext not in allowed_extensions:
        raise ValueError(f'Тип файла .{ext} не поддерживается. Допустимые расширения: {", ".join(allowed_extensions)}')

    attachment_type = ChatAttachment.detect_type(original_name, mime_type)
    max_size = ChatAttachment.get_max_size_bytes(attachment_type)
    file_size = getattr(file, 'size', None)
    if file_size is None:
        current = file.tell()
        file.seek(0, 2)
        file_size = file.tell()
        file.seek(current)
    if file_size > max_size:
        raise ValueError(f'Размер файла превышает допустимый лимит {max_size // (1024 * 1024)} МБ')
    return attachment_type, file_size


def _lock_room(room: ChatRoom) -> ChatRoom:
    """Загружает актуальную комнату под блокировкой, согласованной с её удалением"""

    return (
        ChatRoom.objects.select_for_update(of=('self',))
        .select_related('customer', 'seller', 'seller__owner')
        .get(pk=room.pk)
    )


def _create_message(*, room: ChatRoom, sender=None, **kwargs) -> ChatMessage:
    """Выделяет следующую позицию; вызывается только под блокировкой комнаты"""

    room.last_message_position += 1
    message = ChatMessage.objects.create(
        room=room,
        position=room.last_message_position,
        sender=sender,
        sender_role=get_sender_role(room=room, sender=sender) if sender else 'unknown',
        **kwargs,
    )
    room.last_message_at = message.created_at
    ChatRoom.objects.filter(pk=room.pk).update(
        last_message_at=message.created_at,
        last_message_position=message.position,
    )
    return message


def send_message(*, room: ChatRoom, sender, text: str, reply_to_id: int | None = None) -> ChatMessage:
    """Создаёт текстовое сообщение, обновляет last_message_at, пушит по WS и уведомляет"""

    text = validate_message_text(text)
    with transaction.atomic():
        room = _lock_room(room)
        _assert_can_send(room=room, sender=sender)
        reply_to = _get_reply_to(room=room, reply_to_id=reply_to_id)
        message = _create_message(room=room, sender=sender, reply_to=reply_to, text=text)

    room.last_message_at = message.created_at
    transaction.on_commit(lambda: _notify_message_sent(room=room, message=message))
    return message


def _prepare_chat_image(file, original_name: str):
    """Проверяет изображение и преобразует его в WebP, сохраняя анимацию"""

    try:
        file.seek(0)
        with Image.open(file) as image:
            max_pixels = get_max_upload_image_pixels()
            if max_pixels and image.width * image.height > max_pixels:
                raise ValueError(f'Разрешение изображения не должно превышать {max_pixels} пикселей')
            if image.format in ('GIF', 'PNG', 'WEBP') and getattr(image, 'is_animated', False):
                extension = image.format.lower()
                file.seek(0)
                return file, f'{PurePosixPath(original_name).stem}.{extension}', f'image/{extension}'
            converted = ImageOps.exif_transpose(image)
            if converted.mode not in ('RGB', 'RGBA'):
                has_alpha = converted.mode == 'LA' or (converted.mode == 'P' and 'transparency' in converted.info)
                converted = converted.convert('RGBA' if has_alpha else 'RGB')
            buffer = BytesIO()
            converted.save(buffer, format='WEBP', quality=80, method=6, optimize=True, lossless=False)
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError('Файл не является поддерживаемым изображением') from exc
    return ContentFile(buffer.getvalue()), f'{PurePosixPath(original_name).stem}.webp', 'image/webp'


def _upload_attachment(*, room: ChatRoom, file, original_name: str, mime_type: str) -> ChatAttachment:
    """Проверяет и загружает файл без блокировки комнаты и без записи в БД"""

    attachment_type, file_size = _attachment_data(file=file, original_name=original_name, mime_type=mime_type)
    stored_name = original_name
    if attachment_type == ChatAttachmentTypeChoices.IMAGE:
        file, stored_name, mime_type = _prepare_chat_image(file, original_name)
        file_size = file.size
    attachment = ChatAttachment(
        message=ChatMessage(room=room),
        attachment_type=attachment_type,
        original_name=original_name[:255],
        file_size=file_size,
        mime_type=mime_type[:128],
    )
    attachment.file.save(stored_name, file, save=False)
    return attachment


def _discard_attachment(attachment: ChatAttachment) -> None:
    try:
        attachment.file.delete(save=False)
    except Exception:
        logger.exception('Не удалось удалить вложение отклонённого сообщения room #%s', attachment.message.room_id)


def send_message_with_attachment(
    *,
    room: ChatRoom,
    sender,
    file,
    original_name: str,
    mime_type: str = '',
    text: str = '',
    reply_to_id: int | None = None,
) -> ChatMessage:
    """Атомарно создаёт сообщение с обязательным проверенным вложением"""

    text = validate_message_text(text, allow_empty=True)
    _assert_can_send(room=room, sender=sender)
    _get_reply_to(room=room, reply_to_id=reply_to_id)
    attachment = _upload_attachment(room=room, file=file, original_name=original_name, mime_type=mime_type)
    try:
        with transaction.atomic():
            room = _lock_room(room)
            _assert_can_send(room=room, sender=sender)
            reply_to = _get_reply_to(room=room, reply_to_id=reply_to_id)
            message = _create_message(room=room, sender=sender, reply_to=reply_to, text=text)
            attachment.message = message
            attachment.save()
    except Exception:
        _discard_attachment(attachment)
        raise

    room.last_message_at = message.created_at
    transaction.on_commit(lambda: _notify_message_sent(room=room, message=message))
    return message


def attach_file(*, message: ChatMessage, file, original_name: str, mime_type: str = '') -> ChatAttachment:
    """Прикрепляет файл и перепроверяет права под той же блокировкой, что и удаление чата"""

    _assert_can_send(room=message.room, sender=message.sender)
    attachment = _upload_attachment(room=message.room, file=file, original_name=original_name, mime_type=mime_type)
    try:
        with transaction.atomic():
            room = _lock_room(message.room)
            _assert_can_send(room=room, sender=message.sender)
            attachment.message = message
            attachment.save()
    except Exception:
        _discard_attachment(attachment)
        raise

    def notify():
        try:
            _push_message_to_websocket(room=room, message=message, event='message.updated')
        except Exception:
            logger.exception('Ошибка при WebSocket push вложения для message #%s', message.pk)

    transaction.on_commit(notify)
    return attachment


def send_system_message(*, room: ChatRoom, message_type: str, text: str, event_type: str = '') -> ChatMessage:
    """Добавляет системное уведомление в общую историю и синхронизирует устройства"""

    if event_type and event_type not in ChatMessageEventChoices.values:
        raise ValueError('Неизвестное событие системного сообщения')
    if message_type not in ChatSystemMessageTypeChoices.values:
        raise ValueError('Неизвестный тип системного сообщения')
    with transaction.atomic():
        room = _lock_room(room)
        if not room.is_active:
            raise PermissionError('Комната удалена')
        message = _create_message(
            room=room, kind=ChatMessageKindChoices.SYSTEM, message_type=message_type, text=text, event_type=event_type
        )

        def notify():
            try:
                _push_message_to_websocket(room=room, message=message)
            except Exception:
                logger.exception('Ошибка WebSocket push системного сообщения room #%s', room.pk)

        transaction.on_commit(notify)
    return message


# ---------------------------------------------------------------------------
# Прочитанность
# ---------------------------------------------------------------------------


def get_read_positions(room: ChatRoom) -> dict[str, int]:
    return {'customer': room.customer_read_position, 'seller': room.seller_read_position}


def mark_room_read(*, room: ChatRoom, user, last_message_id: int | None = None) -> int:
    """Монотонно продвигает отметку стороны и рассылает один компактный курсор"""

    with transaction.atomic():
        room = _lock_room(room)
        assert_room_member(room, user)
        position = room.last_message_position
        if last_message_id is not None:
            position = (
                ChatMessage.objects.filter(room=room, pk=last_message_id).values_list('position', flat=True).first()
            )
            if position is None:
                raise ValueError('Последнее показанное сообщение не найдено в этой комнате')
        role = get_sender_role(room=room, sender=user)
        if role not in ('customer', 'seller'):
            return 0
        field = f'{role}_read_position'
        if position <= getattr(room, field):
            return 0
        updated = _unread_messages(user=user).filter(room=room, position__lte=position).count()
        ChatRoom.objects.filter(pk=room.pk).update(**{field: position})
        event = {'type': 'chat.room.read', 'room_id': room.pk, 'reader_role': role, 'position': position}
        recipient_ids = _chat_room_recipient_ids(room) | {user.pk}
        transaction.on_commit(lambda: _push_room_event(event=event, recipient_ids=recipient_ids))
    return updated


def _unread_messages(*, user):
    """Считает входящие сообщения покупателя и продавца, исключая поддержку и системные события"""

    from seller.models import SellerMembership

    memberships = SellerMembership.objects.filter(user=user, status='active', is_active=True).values('seller_id')
    customer = Q(room__customer_id=user.pk, position__gt=F('room__customer_read_position')) & ~Q(sender_role='customer')
    seller = (
        ~Q(room__customer_id=user.pk)
        & (Q(room__seller__owner_id=user.pk) | Q(room__seller_id__in=memberships))
        & Q(position__gt=F('room__seller_read_position'))
        & ~Q(sender_role='seller')
    )
    return ChatMessage.objects.filter(room__is_active=True, kind=ChatMessageKindChoices.USER).filter(customer | seller)


def get_unread_count(*, room: ChatRoom, user) -> int:
    """Количество непрочитанных сообщений в room для данного user."""
    return _unread_messages(user=user).filter(room=room).count()


def get_unread_counts_for_rooms(*, room_ids: list[int], user) -> dict[int, int]:
    """Словарь {room_id: unread_count} для списка комнат."""
    from django.db.models import Count

    qs = _unread_messages(user=user).filter(room_id__in=room_ids).values('room_id').annotate(cnt=Count('id'))
    return {row['room_id']: row['cnt'] for row in qs}


# ---------------------------------------------------------------------------
# WebSocket push (внутренние)
# ---------------------------------------------------------------------------


def get_typing_recipient_ids(*, user, room_id: int) -> set[int] | None:
    """Возвращает адресатов typing-события или None при отсутствии доступа"""

    room = (
        ChatRoom.objects.select_related('customer', 'seller', 'seller__owner')
        .filter(pk=room_id, is_active=True)
        .first()
    )
    if room is None or not is_room_member(room, user):
        return None
    return _chat_message_recipient_ids(room=room, sender=user)


def get_chat_contact_ids(user) -> set[int]:
    """Возвращает пользователей, которым доступен presence текущего пользователя"""

    from seller.models import Seller, SellerMembership

    represented_seller_ids = set(Seller.objects.filter(owner=user).values_list('pk', flat=True))
    represented_seller_ids.update(
        SellerMembership.objects.filter(user=user, status='active', is_active=True).values_list('seller_id', flat=True)
    )
    assigned_room_ids = set(
        ChatSupportRequest.objects.filter(
            assignee=user,
            status=ChatSupportRequestStatusChoices.IN_PROGRESS,
        ).values_list('room_id', flat=True)
    )

    room_filter = Q(customer=user) | Q(seller_id__in=represented_seller_ids) | Q(pk__in=assigned_room_ids)
    if user.is_staff and user.is_superuser:
        room_filter |= Q(room_type=ChatRoomTypeChoices.SUPPORT)
    rooms = list(
        ChatRoom.objects.filter(room_filter, status=ChatRoomStatusChoices.OPEN, is_active=True).select_related(
            'customer', 'seller', 'seller__owner'
        )
    )

    contact_ids: set[int] = set()
    counterpart_seller_ids: set[int] = set()
    relevant_room_ids = {room.pk for room in rooms}
    for room in rooms:
        is_customer = room.customer_id == user.pk
        is_seller = room.seller_id in represented_seller_ids
        is_support = room.pk in assigned_room_ids
        if (
            is_seller or is_support or (user.is_superuser and room.room_type == ChatRoomTypeChoices.SUPPORT)
        ) and room.customer.is_active:
            contact_ids.add(room.customer_id)
        if room.seller_id and (is_customer or is_support):
            counterpart_seller_ids.add(room.seller_id)

    if counterpart_seller_ids:
        contact_ids.update(
            Seller.objects.filter(pk__in=counterpart_seller_ids, owner__is_active=True).values_list(
                'owner_id', flat=True
            )
        )
        contact_ids.update(
            SellerMembership.objects.filter(
                seller_id__in=counterpart_seller_ids,
                user__is_active=True,
                status='active',
                is_active=True,
            ).values_list('user_id', flat=True)
        )

    contact_ids.update(
        ChatSupportRequest.objects.filter(
            room_id__in=relevant_room_ids,
            assignee__is_active=True,
            status=ChatSupportRequestStatusChoices.IN_PROGRESS,
        ).values_list('assignee_id', flat=True)
    )
    if any(room.room_type == ChatRoomTypeChoices.SUPPORT and room.customer_id == user.pk for room in rooms):
        contact_ids.update(
            User.objects.filter(is_active=True, is_staff=True, is_superuser=True).values_list('pk', flat=True)
        )

    return set(User.objects.filter(pk__in=contact_ids, is_active=True).exclude(pk=user.pk).values_list('pk', flat=True))


def _push_message_to_websocket(
    *,
    room: ChatRoom,
    message: ChatMessage,
    event: str = 'message.created',
) -> None:
    """Отправляет сообщение в персональные WebSocket-группы получателей"""
    payload = {
        **serialize_message(message, room=room),
        'type': 'chat.notification',
        'event': event,
        'message_id': message.pk,
    }
    recipient_ids = _chat_room_recipient_ids(room)
    if message.sender_id is not None:
        recipient_ids.add(message.sender_id)
    _push_room_event(event=payload, recipient_ids=recipient_ids)


# ---------------------------------------------------------------------------
# Уведомления (внутренние)
# ---------------------------------------------------------------------------


def _room_deactivated(*, room: ChatRoom, deleted_by=None, using: str = 'default') -> None:
    """Снимает закрепления и планирует доставку события только после успешного коммита"""

    recipient_ids = _chat_room_recipient_ids(room)
    if deleted_by is not None:
        recipient_ids.add(deleted_by.pk)
    ChatRoomPin.objects.using(using).filter(room=room, is_active=True).update(
        is_active=False,
        updated_at=timezone.now(),
    )
    room_id = room.pk
    transaction.on_commit(lambda: _push_room_deleted(room_id=room_id, recipient_ids=recipient_ids), using=using)


def _push_room_deleted(*, room_id: int, recipient_ids: set[int]) -> None:
    """Уведомляет все устройства участников, включая инициатора удаления"""

    event = {'type': 'chat.room.deleted', 'room_id': room_id, 'is_active': False}
    _push_room_event(event=event, recipient_ids=recipient_ids)


def _push_room_event(*, event: dict, recipient_ids: set[int]) -> None:
    """Доставляет событие всем устройствам, изолируя сбой отдельного получателя"""

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    for user_id in recipient_ids:
        try:
            async_to_sync(channel_layer.group_send)(f'chat.user.{user_id}', event)
        except Exception:
            logger.exception('Ошибка при WebSocket push %s пользователю #%s', event['type'], user_id)


def _notify_seller_telegram(*, room: ChatRoom, message: ChatMessage) -> None:
    """Уведомляет владельца продавца о новом сообщении от клиента через Telegram."""
    if not room.seller_id:
        return

    from utils.telegram import send_to_chat

    customer_name = str(room.customer)
    context = ''
    if room.order_id:
        context = f' по заказу #{room.order_id}'
    elif room.product_id:
        context = f' по товару #{room.product_id}'

    attachment = message.attachments.first()
    message_preview = escape(
        message.text[:500] or (f'Вложение: {attachment.original_name}' if attachment else 'Вложение')
    )
    text = (
        f'💬 <b>Новое сообщение от клиента</b>{context}\n'
        f'Клиент: <b>{escape(customer_name)}</b>\n'
        f'Комната: #{room.pk}\n\n'
        f'<i>{message_preview}</i>'
    )
    send_to_chat(text=text, parse_mode='HTML')


def _seller_recipient_ids(room: ChatRoom) -> set[int]:
    """Возвращает активных пользователей стороны продавца"""

    if not room.seller_id:
        return set()

    from seller.models import SellerMembership

    recipient_ids = set(
        SellerMembership.objects.filter(
            seller_id=room.seller_id,
            user__is_active=True,
            status='active',
            is_active=True,
        ).values_list('user_id', flat=True)
    )
    if room.seller.owner.is_active:
        recipient_ids.add(room.seller.owner_id)
    return recipient_ids


def _active_support_assignee_ids(room: ChatRoom) -> set[int]:
    """Возвращает назначенного исполнителя активного обращения"""

    assignee_id = (
        ChatSupportRequest.objects.filter(
            room=room,
            status=ChatSupportRequestStatusChoices.IN_PROGRESS,
        )
        .values_list('assignee_id', flat=True)
        .first()
    )
    return {assignee_id} if assignee_id else set()


def _chat_message_recipient_ids(*, room: ChatRoom, sender) -> set[int]:
    """Возвращает получателей входящего сообщения"""

    if room.room_type == ChatRoomTypeChoices.SELLER_CUSTOMER:
        seller_ids = _seller_recipient_ids(room)
        support_ids = _active_support_assignee_ids(room)
        sender_role = get_sender_role(room=room, sender=sender)

        if sender_role == 'customer':
            recipient_ids = seller_ids | support_ids
        elif sender_role == 'seller':
            recipient_ids = ({room.customer_id} if room.customer.is_active else set()) | support_ids
        elif sender_role == 'support':
            recipient_ids = seller_ids | ({room.customer_id} if room.customer.is_active else set())
        else:
            recipient_ids = set()
        return recipient_ids - {sender.pk}

    if room.room_type == ChatRoomTypeChoices.SUPPORT:
        if sender.pk != room.customer_id:
            return {room.customer_id} if room.customer.is_active else set()
        # Если человек обратился в техподдержку рассылаем уведомление всем суперюзерам
        return set(
            User.objects.filter(is_active=True, is_staff=True, is_superuser=True)
            .exclude(pk=sender.pk)
            .values_list('pk', flat=True)
        )

    return set()


def _chat_room_recipient_ids(room: ChatRoom) -> set[int]:
    """Возвращает всех получателей системного события комнаты"""

    customer_ids = {room.customer_id} if room.customer.is_active else set()
    if room.room_type == ChatRoomTypeChoices.SELLER_CUSTOMER:
        return customer_ids | _seller_recipient_ids(room) | _active_support_assignee_ids(room)
    if room.room_type == ChatRoomTypeChoices.SUPPORT:
        staff_ids = set(
            User.objects.filter(is_active=True, is_staff=True, is_superuser=True).values_list('pk', flat=True)
        )
        return customer_ids | staff_ids
    return customer_ids


def _notify_support_staff_new_request(*, support_request: ChatSupportRequest) -> None:
    """Уведомляет сотрудников админки о новом обращении поддержки"""

    from services.webpush.tasks import send_user_push_task

    url = f'/admin/chat/chatroom/{support_request.room_id}/change/'
    payload = {
        'title': 'В чат позвали поддержку',
        'body': f'Новое обращение в комнате #{support_request.room_id}',
        'url': url,
        'tag': f'chat-support-request-{support_request.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {'url': url, 'room_id': support_request.room_id, 'support_request_id': support_request.pk},
    }
    staff_ids = User.objects.filter(is_active=True, is_staff=True).values_list('pk', flat=True)
    for user_id in staff_ids:
        try:
            send_user_push_task.delay(user_id, payload)
        except Exception:
            logger.exception('Не удалось уведомить сотрудника #%s об обращении #%s', user_id, support_request.pk)


def _notify_incoming_webpush(*, room: ChatRoom, message: ChatMessage) -> None:
    """Ставит Web Push в очередь всем получателям сообщения"""
    from services.webpush.tasks import send_user_push_task

    recipient_ids = _chat_message_recipient_ids(room=room, sender=message.sender)
    if not recipient_ids:
        return

    for user_id in recipient_ids:
        url = (
            f'/account/messages?room={room.pk}'
            if user_id == room.customer_id
            else f'/admin/chat/chatroom/{room.pk}/change/'
        )
        attachment = message.attachments.first()
        body = message.text[:120] or (f'Вложение: {attachment.original_name}' if attachment else 'Вложение')
        payload = {
            'title': room.seller.name
            if user_id == room.customer_id and message.sender_role == 'seller' and room.seller_id
            else 'Новое сообщение',
            'body': body,
            'url': url,
            'tag': f'chat-room-{room.pk}',
            'renotify': True,
            'requireInteraction': True,
            'silent': False,
            'vibrate': [200, 100, 200],
            'data': {
                'url': url,
                'room_id': room.pk,
            },
        }
        try:
            send_user_push_task.delay(user_id, payload)
        except Exception:
            logger.exception('Не удалось поставить Web Push в очередь для пользователя #%s', user_id)
