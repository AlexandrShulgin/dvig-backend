"""REST API чатов (django-ninja).

Источник истины для всех операций с чатами:
- создание / получение комнаты;
- отправка сообщения;
- загрузка вложения;
- история сообщений с пагинацией;
- список диалогов с unread-счётчиком;
- персональный порядок закреплённых диалогов;
- вызов, назначение и закрытие обращения поддержки;
- отметка прочитанным.

WebSocket используется только для realtime-push новых сообщений.
"""

from typing import Literal

import logging

from django.db.models import F, Q, Exists, OuterRef, Prefetch, Subquery

from constance import config

from seller.models import Seller
from catalog.models import Picture, ProductStock
from common.exceptions import APIError

from . import services
from .models import (
    ChatRoom,
    ChatMessage,
    ChatRoomPin,
    ChatSupportRequest,
    ChatSupportRequestStatusChoices,
)
from .schemas import (
    ChatRoomSchema,
    CreateRoomInput,
    SendMessageInput,
    ChatMessageSchema,
    ChatRoomPinSchema,
    SetChatRoomPinsInput,
    AttachmentUploadSchema,
    PaginatedMessagesSchema,
    ChatProductSummarySchema,
    ChatSupportRequestSchema,
    SendAttachmentMessageInput,
)
from .serialization import serialize_message

from ninja import File, Form, UploadedFile
from ninja_extra import route, api_controller
from ninja.errors import HttpError
from ninja.security import django_auth


logger = logging.getLogger(__name__)


def _get_room_or_404(room_id: int, *, include_inactive: bool = False) -> ChatRoom:
    rooms = ChatRoom.objects.select_related('customer', 'seller', 'seller__owner').filter(pk=room_id)
    if not include_inactive:
        rooms = rooms.filter(is_active=True)
    room = rooms.first()
    if room is None:
        raise HttpError(status_code=404, message='Комната не найдена')
    return room


def _serialize_message(msg: ChatMessage, *, room: ChatRoom) -> ChatMessageSchema:
    return ChatMessageSchema(**serialize_message(msg, room=room))


def _serialize_support_request(support_request: ChatSupportRequest | None) -> ChatSupportRequestSchema | None:
    """Преобразует текущее обращение поддержки в API-схему"""

    if support_request is None:
        return None
    return ChatSupportRequestSchema(
        id=support_request.pk,
        status=support_request.status,
        requested_by_id=support_request.requested_by_id,
        assignee_id=support_request.assignee_id,
        assignee_name=(
            services.get_user_display_name(support_request.assignee) if support_request.assignee_id else None
        ),
        created_at=support_request.created_at,
        taken_at=support_request.taken_at,
        closed_at=support_request.closed_at,
    )


def _serialize_product(product) -> ChatProductSummarySchema | None:
    """Собирает краткую карточку товара для комнаты чата"""

    if product is None:
        return None
    price = product.min_price
    if price is None and (stocks := getattr(product, 'chat_price_stocks', ())):
        price = stocks[0].price
    return ChatProductSummarySchema(
        id=product.pk,
        name=product.name,
        slug=product.slug,
        sku=product.sku,
        oem=product.legacy_oem,
        oem_codes=product.effective_oem_codes,
        price=price,
        seller=product.seller,
        brand_name=product.brand.name if product.brand_id else None,
        images=[picture.image.url for picture in getattr(product, 'prefetched_pictures', [])],
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


@api_controller('/chat', tags=['chat'])
class ChatController:
    """Чаты: покупатель ↔ продавец / техподдержка / AI"""

    @route.get(
        path='/rooms',
        summary='Список диалогов',
        response=list[ChatRoomSchema],
        auth=django_auth,
    )
    def list_rooms(
        self,
        request,
        q: str | None = None,
        room_filter: Literal['all', 'orders', 'unread'] = 'all',
    ):
        """Возвращает диалоги, в которых участвует текущий пользователь.

        Клиент видит только свои rooms (customer == user).
        Сотрудник продавца / суперюзер видят rooms своего продавца.
        Закреплённые комнаты идут первыми по `pin_position` от 0 до 9,
        остальные - по времени последнего сообщения. Незакреплённые комнаты
        возвращаются с `pin_position=null`.
        """
        user = request.user
        query = (q or '').strip()
        if len(query) > 100:
            raise HttpError(status_code=400, message='Поисковый запрос не должен превышать 100 символов')

        last_messages = (
            ChatMessage.objects.select_related('sender', 'reply_to', 'reply_to__sender')
            .order_by('-position')
            .prefetch_related('attachments')[:1]
        )
        room_relations = ('seller', 'customer', 'product', 'product__brand', 'product__seller')
        room_prefetches = (
            Prefetch(
                'product__stock_items',
                queryset=ProductStock.objects.filter(is_active=True, warehouse__is_active=True).order_by('price'),
                to_attr='chat_price_stocks',
            ),
            Prefetch(
                'product__pictures',
                queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                to_attr='prefetched_pictures',
            ),
            Prefetch('messages', queryset=last_messages, to_attr='prefetched_last_messages'),
            Prefetch(
                'support_requests',
                queryset=ChatSupportRequest.objects.filter(
                    status__in=(
                        ChatSupportRequestStatusChoices.REQUESTED,
                        ChatSupportRequestStatusChoices.IN_PROGRESS,
                    )
                ).select_related('requested_by', 'assignee'),
                to_attr='active_support_requests',
            ),
        )

        if user.is_staff or user.is_superuser:
            rooms_qs = ChatRoom.objects.select_related(*room_relations).prefetch_related(*room_prefetches)
        else:
            from seller.models import SellerMembership

            seller_ids = list(
                SellerMembership.objects.filter(user=user, status='active', is_active=True).values_list(
                    'seller_id', flat=True
                )
            )
            owned_seller_ids = list(Seller.objects.filter(owner=user).values_list('id', flat=True))
            seller_ids = list(set(seller_ids + owned_seller_ids))

            rooms_qs = (
                ChatRoom.objects.select_related(*room_relations)
                .prefetch_related(*room_prefetches)
                .filter(Q(customer=user) | Q(seller_id__in=seller_ids))
            )

        rooms_qs = rooms_qs.filter(is_active=True)

        if query:
            message_match = ChatMessage.objects.filter(room_id=OuterRef('pk'), text__icontains=query)
            rooms_qs = rooms_qs.annotate(search_message_match=Exists(message_match)).filter(
                Q(seller__name__icontains=query)
                | Q(product__name__icontains=query)
                | Q(product__sku__icontains=query)
                | Q(search_message_match=True)
                | (Q(order_id=int(query)) if query.isdecimal() else Q())
            )

        if room_filter == 'orders':
            rooms_qs = rooms_qs.filter(order_id__isnull=False)
        elif room_filter == 'unread':
            unread_message = services._unread_messages(user=user).filter(room_id=OuterRef('pk'))
            rooms_qs = rooms_qs.annotate(has_unread=Exists(unread_message)).filter(has_unread=True)

        pin_position = ChatRoomPin.objects.filter(user=user, room_id=OuterRef('pk'), is_active=True).values(
            'sort_order'
        )[:1]
        rooms_qs = rooms_qs.annotate(pin_position=Subquery(pin_position)).order_by(
            F('pin_position').asc(nulls_last=True), '-last_message_at', '-created_at'
        )

        rooms = list(rooms_qs[:100])
        room_ids = [r.pk for r in rooms]
        unread_map = services.get_unread_counts_for_rooms(room_ids=room_ids, user=user)

        return [
            ChatRoomSchema(
                id=room.pk,
                room_type=room.room_type,
                status=room.status,
                seller_id=room.seller_id,
                customer_id=room.customer_id,
                order_id=room.order_id,
                product_id=room.product_id,
                product=_serialize_product(room.product),
                last_message=(
                    _serialize_message(room.prefetched_last_messages[0], room=room)
                    if room.prefetched_last_messages
                    else None
                ),
                last_message_at=room.last_message_at,
                created_at=room.created_at,
                read_positions=services.get_read_positions(room),
                unread_count=unread_map.get(room.pk, 0),
                pin_position=room.pin_position,
                support_request=_serialize_support_request(
                    room.active_support_requests[0] if room.active_support_requests else None
                ),
            )
            for room in rooms
        ]

    @route.put(
        path='/rooms/pins',
        summary='Сохранить порядок закреплённых диалогов',
        response={200: list[ChatRoomPinSchema], 400: dict, 403: dict},
        auth=django_auth,
    )
    def set_room_pins(self, request, data: SetChatRoomPinsInput):
        """Заменяет персональный список закреплённых диалогов целиком.

        `room_ids` передаются в желаемом порядке, от первой позиции к последней.
        Допускается не более 10 уникальных комнат, доступных текущему пользователю.
        Пустой список снимает все закрепления. Комнаты, отсутствующие в новом
        списке, также открепляются. Позиции в ответе нумеруются от 0 до 9.

        Закрепления персональные: покупатель, владелец продавца, его сотрудники
        и администраторы управляют собственными списками независимо.
        """

        try:
            return services.set_room_pins(user=request.user, room_ids=data.room_ids)
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None

    @route.delete(
        path='/rooms/{room_id}',
        summary='Удалить диалог для всех участников',
        response={204: None},
        auth=django_auth,
    )
    def delete_room(self, request, room_id: int):
        room = _get_room_or_404(room_id, include_inactive=True)
        try:
            services.delete_room(room=room, deleted_by=request.user)
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None
        return 204, None

    @route.post(
        path='/rooms',
        summary='Создать или получить диалог',
        response={200: ChatRoomSchema, 201: ChatRoomSchema},
        auth=django_auth,
    )
    def create_or_get_room(self, request, data: CreateRoomInput):
        """Создаёт новый диалог или возвращает существующий открытый.

        Для seller_customer: продавец берётся из order_id или product_id автоматически,
        либо передаётся явно через seller_id.
        Для support/ai: seller_id не нужен.
        """
        # Проверяем совместимость параметров
        if data.room_type == 'seller_customer' and not data.seller_id and not data.order_id and not data.product_id:
            raise HttpError(
                status_code=400, message='Для диалога с продавцом укажите seller_id, product_id или order_id'
            )

        try:
            room, created = services.get_or_create_room(
                customer=request.user,
                seller_id=data.seller_id,
                order_id=data.order_id,
                product_id=data.product_id,
                room_type=data.room_type,
            )
        except services.ChatRoomDailyLimitError as exc:
            raise APIError(
                message=str(exc),
                status_code=429,
                code='chat_daily_limit_exceeded',
                details={'limit': config.CHAT_DAILY_CREATED_ROOMS_LIMIT},
            ) from exc
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from exc
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc

        if room.product_id:
            room = (
                ChatRoom.objects.select_related('product', 'product__brand', 'product__seller')
                .prefetch_related(
                    Prefetch(
                        'product__stock_items',
                        queryset=ProductStock.objects.filter(is_active=True, warehouse__is_active=True).order_by(
                            'price'
                        ),
                        to_attr='chat_price_stocks',
                    ),
                    Prefetch(
                        'product__pictures',
                        queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                        to_attr='prefetched_pictures',
                    ),
                )
                .get(pk=room.pk)
            )

        schema = ChatRoomSchema(
            id=room.pk,
            room_type=room.room_type,
            status=room.status,
            seller_id=room.seller_id,
            customer_id=room.customer_id,
            order_id=room.order_id,
            product_id=room.product_id,
            product=_serialize_product(room.product),
            last_message=None,
            last_message_at=room.last_message_at,
            created_at=room.created_at,
            read_positions=services.get_read_positions(room),
            unread_count=services.get_unread_count(room=room, user=request.user),
            support_request=None,
        )
        return (201 if created else 200), schema

    @route.get(
        path='/rooms/{room_id}/messages',
        summary='История сообщений',
        response=PaginatedMessagesSchema,
        auth=django_auth,
    )
    def list_messages(self, request, room_id: int, before_id: int | None = None, limit: int | None = None):
        """Возвращает единую историю в порядке позиций с курсором before_id"""

        room = _get_room_or_404(room_id)
        try:
            services.assert_room_member(room, request.user)
        except PermissionError:
            raise HttpError(status_code=403, message='Нет доступа к этой комнате') from None
        limit = min(
            max(limit if limit is not None else config.CHAT_MESSAGES_PAGE_SIZE, 1), config.CHAT_MESSAGES_MAX_PAGE_SIZE
        )
        messages = (
            ChatMessage.objects.filter(room=room)
            .select_related('sender', 'reply_to', 'reply_to__sender')
            .prefetch_related('attachments')
        )
        if before_id is not None:
            position = ChatMessage.objects.filter(room=room, pk=before_id).values_list('position', flat=True).first()
            if position is None:
                raise HttpError(status_code=400, message='Курсор сообщения не найден в этой комнате')
            messages = messages.filter(position__lt=position)
        page = list(messages.order_by('-position')[: limit + 1])
        has_next = len(page) > limit
        page = page[:limit]
        return PaginatedMessagesSchema(
            results=[_serialize_message(message, room=room) for message in reversed(page)],
            read_positions=services.get_read_positions(room),
            count=len(page),
            has_next=has_next,
            next_before_id=page[-1].pk if has_next else None,
        )

    @route.post(
        path='/rooms/{room_id}/messages',
        summary='Отправить сообщение',
        response=ChatMessageSchema,
        auth=django_auth,
    )
    def send_message(self, request, room_id: int, data: SendMessageInput):
        """Создаёт текстовое сообщение и пушит по WS остальным участникам."""
        room = _get_room_or_404(room_id)

        try:
            message = services.send_message(
                room=room,
                sender=request.user,
                text=data.text,
                reply_to_id=data.reply_to_id,
            )
        except services.ChatMessageBlockedError as exc:
            raise APIError(message=str(exc), status_code=400, code='chat_message_blocked') from exc
        except PermissionError:
            raise HttpError(status_code=403, message='Нет доступа к этой комнате') from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc

        return _serialize_message(message, room=message.room)

    @route.post(
        path='/rooms/{room_id}/messages/attachment',
        summary='Отправить сообщение с обязательным вложением',
        response=ChatMessageSchema,
        auth=django_auth,
    )
    def send_attachment_message(
        self,
        request,
        room_id: int,
        data: Form[SendAttachmentMessageInput],
        file: File[UploadedFile],
    ):
        """Создаёт сообщение с файлом атомарно; текст можно не передавать"""

        room = _get_room_or_404(room_id)
        try:
            message = services.send_message_with_attachment(
                room=room,
                sender=request.user,
                file=file,
                original_name=file.name,
                mime_type=file.content_type or '',
                text=data.text,
                reply_to_id=data.reply_to_id,
            )
        except services.ChatMessageBlockedError as exc:
            raise APIError(message=str(exc), status_code=400, code='chat_message_blocked') from exc
        except PermissionError:
            raise HttpError(status_code=403, message='Нет доступа к этой комнате') from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc
        return _serialize_message(message, room=message.room)

    @route.post(
        path='/rooms/{room_id}/support/request',
        summary='Позвать поддержку в диалог',
        response={200: ChatSupportRequestSchema, 201: ChatSupportRequestSchema, 400: dict, 403: dict},
        auth=django_auth,
    )
    def request_support(self, request, room_id: int):
        """Создаёт обращение от покупателя или представителя продавца

        Повторный вызов при незакрытом обращении идемпотентен и возвращает его
        с HTTP 200. После закрытия можно создать новое обращение.
        """

        room = _get_room_or_404(room_id)
        try:
            support_request, created = services.request_support(room=room, requested_by=request.user)
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc
        return (201 if created else 200), _serialize_support_request(support_request)

    @route.post(
        path='/rooms/{room_id}/support/take',
        summary='Взять обращение поддержки в работу',
        response={200: ChatSupportRequestSchema, 400: dict, 403: dict},
        auth=django_auth,
    )
    def take_support_request(self, request, room_id: int):
        """Назначает обращение текущему staff-пользователю

        Повторный вызов тем же сотрудником идемпотентен. Другой сотрудник не
        может перехватить уже принятое обращение.
        """

        room = _get_room_or_404(room_id)
        try:
            support_request, _ = services.take_support_request(room=room, assignee=request.user)
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc
        return _serialize_support_request(support_request)

    @route.post(
        path='/rooms/{room_id}/support/close',
        summary='Закрыть обращение поддержки',
        response={200: ChatSupportRequestSchema, 400: dict, 403: dict},
        auth=django_auth,
    )
    def close_support_request(self, request, room_id: int):
        """Закрывает обращение назначенным сотрудником или суперпользователем"""

        room = _get_room_or_404(room_id)
        try:
            support_request, _ = services.close_support_request(room=room, closed_by=request.user)
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc
        return _serialize_support_request(support_request)

    @route.post(
        path='/rooms/{room_id}/messages/{message_id}/attachments',
        summary='Загрузить вложение к сообщению',
        response=AttachmentUploadSchema,
        auth=django_auth,
    )
    def upload_attachment(
        self,
        request,
        room_id: int,
        message_id: int,
        file: UploadedFile = File(...),  # noqa: B008
    ):
        """Прикрепляет файл к существующему сообщению.

        Поддерживаемые типы:
        - Изображения (≤ 5 МБ): jpg, jpeg, png, webp, gif
        - Файлы (≤ 5 МБ): pdf, doc, docx, xls, xlsx, zip, rar, txt, csv
        - Видео (≤ 25 МБ): mp4, mov, avi, webm
        """
        room = _get_room_or_404(room_id)

        try:
            services.assert_room_member(room, request.user)
        except PermissionError:
            raise HttpError(status_code=403, message='Нет доступа к этой комнате') from None

        message = ChatMessage.objects.filter(pk=message_id, room=room, sender=request.user).first()
        if message is None:
            raise HttpError(status_code=404, message='Сообщение не найдено или вы не его автор')

        try:
            attachment = services.attach_file(
                message=message,
                file=file,
                original_name=file.name,
                mime_type=file.content_type or '',
            )
        except PermissionError as exc:
            raise HttpError(status_code=403, message=str(exc)) from None
        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from exc

        return AttachmentUploadSchema(
            id=attachment.pk,
            message_id=message.pk,
            attachment_type=attachment.attachment_type,
            original_name=attachment.original_name,
            file_size=attachment.file_size,
            mime_type=attachment.mime_type,
            url=attachment.file.url,
        )

    @route.post(
        path='/rooms/{room_id}/read',
        summary='Отметить сообщения прочитанными',
        response=dict,
        auth=django_auth,
    )
    def mark_read(self, request, room_id: int, last_message_id: int | None = None):
        """Отмечает все непрочитанные сообщения в комнате прочитанными."""
        room = _get_room_or_404(room_id)

        try:
            updated = services.mark_room_read(room=room, user=request.user, last_message_id=last_message_id)
        except PermissionError:
            raise HttpError(status_code=403, message='Нет доступа к этой комнате') from None

        except ValueError as exc:
            raise HttpError(status_code=400, message=str(exc)) from None

        return {'updated': updated}
