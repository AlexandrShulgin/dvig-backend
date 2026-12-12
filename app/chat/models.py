"""Модели чатов.

Поддерживаемые типы диалогов:
- seller_customer — продавец ↔ покупатель (общий или по конкретному заказу/товару);
- support — автоматический чат с техподдержкой (seller = null);
- ai — чат с AI-помощником (seller = null, планируется).

Связь с заказом:
  Продавец (seller) опционален — он уже известен из order.seller или product через catalog,
  и не нужен для support/ai-комнат. Когда order задан, seller заполняется автоматически
  через clean() в сервисе. Поле хранится денормализованно для быстрых запросов
  «все диалоги продавца».

Транспорт:
- REST (chat/controllers.py) — источник истины: создание room, отправка, история, unread.
- WebSocket (chat/consumers.py) — только realtime push новых сообщений.

Вложения:
- ChatAttachment — файлы к сообщениям, хранятся в приватном S3-хранилище.
  Поддерживаемые типы: изображения (JPEG, PNG, WEBP, GIF), файлы (PDF, DOC, DOCX,
  XLS, XLSX, ZIP, RAR, TXT, CSV), аудио (MP3, WAV, OGG, M4A, AAC, FLAC, OPUS),
  видео (MP4, MOV, AVI, WEBM).
  Лимиты: изображения/файлы — 5 МБ, аудио/видео — 25 МБ.

TODO: стикеры — ChatStickerPack / ChatSticker.
"""

from uuid import uuid4
from pathlib import PurePosixPath

from django.db import models, transaction
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from constance import config

from common.fields import SmartForeignKey
from common.models import ActiveModel, RandomIdModel, SortOrderMixin, TimeStampedModel, BaseTimeStampedModel
from common.choices import BaseTextChoices
from project.storages import private_media_storage
from common.constraints import SmartUniqueConstraint


ATTACHMENT_EXTENSION_SETTINGS = (
    'CHAT_ATTACHMENT_IMAGE_EXTENSIONS',
    'CHAT_ATTACHMENT_FILE_EXTENSIONS',
    'CHAT_ATTACHMENT_AUDIO_EXTENSIONS',
    'CHAT_ATTACHMENT_VIDEO_EXTENSIONS',
)

User = get_user_model()


class ChatRoomTypeChoices(BaseTextChoices):
    SELLER_CUSTOMER = 'seller_customer', 'Продавец ↔ Покупатель'
    SUPPORT = 'support', 'Техподдержка'
    AI = 'ai', 'AI-помощник'


class ChatRoomStatusChoices(BaseTextChoices):
    OPEN = 'open', 'Открыт'
    CLOSED = 'closed', 'Закрыт'


class ChatSupportRequestStatusChoices(BaseTextChoices):
    REQUESTED = 'requested', 'Ожидает поддержки'
    IN_PROGRESS = 'in_progress', 'В работе'
    CLOSED = 'closed', 'Закрыто'


class ChatSystemMessageTypeChoices(BaseTextChoices):
    INFO = 'info', 'Информация'
    WARN = 'warn', 'Предупреждение'
    ERROR = 'error', 'Ошибка'
    SUCCESS = 'success', 'Успех'


class ChatMessageEventChoices(BaseTextChoices):
    ORDER_CREATED = 'order_created', 'Заказ оформлен'


class ChatMessageKindChoices(BaseTextChoices):
    USER = 'user', 'Сообщение'
    SYSTEM = 'system', 'Системное уведомление'


class ChatAttachmentTypeChoices(BaseTextChoices):
    FILE = 'file', 'Файл'
    AUDIO = 'audio', 'Аудио'
    VIDEO = 'video', 'Видео'
    IMAGE = 'image', 'Изображение'


def attachment_upload_to(instance, filename: str) -> str:
    """Путь к вложению: chat/attachments/{room_id}/{uuid}{ext}"""
    suffix = PurePosixPath(filename).suffix or ''
    return f'chat/attachments/{instance.message.room_id}/{uuid4().hex}{suffix}'


def get_attachment_extensions(setting_name: str | None = None) -> tuple[str, ...]:
    """Возвращает актуальные расширения вложений из Constance"""

    setting_names = (setting_name,) if setting_name else ATTACHMENT_EXTENSION_SETTINGS
    return tuple(
        dict.fromkeys(
            extension.strip().lower().lstrip('.')
            for name in setting_names
            for extension in str(getattr(config, name)).split(',')
            if extension.strip().lstrip('.')
        )
    )


def validate_chat_attachment_extension(value) -> None:
    """Проверяет расширение вложения по актуальным настройкам Constance"""

    extension = PurePosixPath(str(value)).suffix.lstrip('.').lower()
    allowed_extensions = get_attachment_extensions()
    if extension not in allowed_extensions:
        raise ValidationError(
            f'Расширение «{extension or "без расширения"}» не поддерживается. '
            f'Разрешены: {", ".join(allowed_extensions)}'
        )


class ChatRoom(RandomIdModel, TimeStampedModel, ActiveModel):
    """Комната (диалог) чата.

    Продавец (seller) опционален:
    - seller_customer: seller обязателен (продавец явно задан или выводится из order)
    - support / ai: seller = null

    Связь с заказом (order) задаёт контекст диалога; поле seller в этом случае
    дублирует order.seller для удобства выборок по продавцу.

    Уникальность «один открытый диалог» на комбинацию (customer, seller, order, product)
    реализована на уровне сервиса: select_for_update + get-or-create.
    """

    room_type = models.CharField(
        verbose_name='Тип комнаты',
        max_length=16,
        choices=ChatRoomTypeChoices,
        default=ChatRoomTypeChoices.SELLER_CUSTOMER,
        db_index=True,
    )
    status = models.CharField(
        verbose_name='Статус',
        max_length=16,
        choices=ChatRoomStatusChoices,
        default=ChatRoomStatusChoices.OPEN,
        db_index=True,
    )
    customer = SmartForeignKey(
        User,
        verbose_name='Покупатель',
        on_delete=models.PROTECT,
        related_name='chat_rooms_as_customer',
    )
    seller = SmartForeignKey(
        to='seller.Seller',
        verbose_name='Продавец',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='chat_rooms',
    )
    order = SmartForeignKey(
        to='order.Order',
        verbose_name='Заказ',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='chat_rooms',
    )
    product = SmartForeignKey(
        to='catalog.Product',
        verbose_name='Товар',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='chat_rooms',
    )
    last_message_at = models.DateTimeField(verbose_name='Последнее сообщение', null=True, blank=True, db_index=True)

    last_message_position = models.PositiveBigIntegerField(default=0, editable=False)
    customer_read_position = models.PositiveBigIntegerField(default=0, editable=False)
    seller_read_position = models.PositiveBigIntegerField(default=0, editable=False)

    objects = models.Manager()

    def save(self, *args, deleted_by=None, **kwargs) -> None:
        """После деактивации существующей комнаты синхронизирует удаление на устройствах участников"""

        update_fields = kwargs.get('update_fields')
        if self._state.adding or self.is_active or (update_fields is not None and 'is_active' not in update_fields):
            super().save(*args, **kwargs)
            return

        using = kwargs.get('using') or self._state.db or 'default'
        with transaction.atomic(using=using):
            was_active = type(self).objects.using(using).select_for_update().filter(pk=self.pk, is_active=True).exists()
            super().save(*args, **kwargs)
            if was_active:
                from .services import _room_deactivated

                _room_deactivated(room=self, deleted_by=deleted_by, using=using)

    class Meta:
        verbose_name = 'Комната чата'
        verbose_name_plural = 'Комнаты чата'
        ordering = ['-last_message_at', '-created_at']
        constraints = [SmartUniqueConstraint(fields=['order'], condition=models.Q(order__isnull=False))]

    def clean(self):
        """Валидация бизнес-инвариантов комнаты"""

        errors = {}

        # seller_customer — продавец обязателен
        if self.room_type == ChatRoomTypeChoices.SELLER_CUSTOMER and not self.seller_id:
            errors['seller'] = 'Для диалога с продавцом необходимо указать продавца'

        # Если задан order — seller должен совпадать
        if self.order_id and self.seller_id:
            order_seller_id = getattr(self.order, 'seller_id', None)
            if order_seller_id and order_seller_id != self.seller_id:
                errors['seller'] = 'Продавец комнаты должен совпадать с продавцом заказа'

        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        parts = [f'#{self.pk}', str(self.customer)]
        if self.seller_id:
            parts.append(str(self.seller))
        if self.order_id:
            parts.append(f'заказ #{self.order_id}')
        if self.product_id:
            parts.append(f'товар #{self.product_id}')
        return ' | '.join(parts)


class ChatRoomPin(SortOrderMixin, BaseTimeStampedModel):
    """Персональное закрепление комнаты с ручным порядком"""

    user = SmartForeignKey(User, verbose_name='Пользователь', on_delete=models.CASCADE, related_name='chat_room_pins')
    room = SmartForeignKey(ChatRoom, verbose_name='Комната', on_delete=models.CASCADE, related_name='pins')

    class Meta:
        verbose_name = 'Закреплённый чат'
        verbose_name_plural = 'Закреплённые чаты'
        ordering = ('sort_order',)
        constraints = [
            SmartUniqueConstraint(fields=['user', 'room']),
            SmartUniqueConstraint(fields=['user', 'sort_order'], condition=models.Q(is_active=True)),
        ]

    def __str__(self) -> str:
        return f'{self.user} → {self.room} ({self.sort_order})'


class ChatSupportRequest(RandomIdModel, TimeStampedModel):
    """Обращение поддержки внутри диалога покупателя с продавцом"""

    room = SmartForeignKey(
        ChatRoom,
        verbose_name='Комната',
        on_delete=models.CASCADE,
        related_name='support_requests',
    )
    requested_by = SmartForeignKey(
        User,
        verbose_name='Инициатор',
        on_delete=models.PROTECT,
        related_name='requested_chat_support_cases',
    )
    assignee = SmartForeignKey(
        User,
        verbose_name='Сотрудник поддержки',
        on_delete=models.PROTECT,
        related_name='assigned_chat_support_cases',
        null=True,
        blank=True,
    )
    closed_by = SmartForeignKey(
        User,
        verbose_name='Закрыл',
        on_delete=models.PROTECT,
        related_name='closed_chat_support_cases',
        null=True,
        blank=True,
    )
    status = models.CharField(
        verbose_name='Статус',
        max_length=16,
        choices=ChatSupportRequestStatusChoices,
        default=ChatSupportRequestStatusChoices.REQUESTED,
        db_index=True,
    )
    taken_at = models.DateTimeField(verbose_name='Взято в работу', null=True, blank=True)
    closed_at = models.DateTimeField(verbose_name='Закрыто', null=True, blank=True)

    objects = models.Manager()

    class Meta:
        verbose_name = 'Обращение поддержки'
        verbose_name_plural = 'Обращения поддержки'
        ordering = ('-created_at',)
        constraints = [
            SmartUniqueConstraint(
                fields=['room'],
                condition=models.Q(
                    status__in=(
                        ChatSupportRequestStatusChoices.REQUESTED,
                        ChatSupportRequestStatusChoices.IN_PROGRESS,
                    )
                ),
            ),
        ]

    def __str__(self) -> str:
        return f'#{self.pk} | room#{self.room_id} | {self.get_status_display()}'


class ChatParticipantRoleChoices(BaseTextChoices):
    CUSTOMER = 'customer', 'Покупатель'
    SELLER = 'seller', 'Продавец'
    SUPPORT = 'support', 'Поддержка'
    UNKNOWN = 'unknown', 'Неизвестно'


class ChatMessage(TimeStampedModel):
    """Единая история сообщений; position задаёт порядок внутри комнаты"""

    room = SmartForeignKey(ChatRoom, verbose_name='Комната', on_delete=models.CASCADE, related_name='messages')
    position = models.PositiveBigIntegerField(verbose_name='Позиция в комнате')
    kind = models.CharField(max_length=8, choices=ChatMessageKindChoices, default=ChatMessageKindChoices.USER)
    sender = SmartForeignKey(
        User, verbose_name='Отправитель', on_delete=models.PROTECT, related_name='chat_messages', null=True, blank=True
    )
    sender_role = models.CharField(
        max_length=16, choices=ChatParticipantRoleChoices, default=ChatParticipantRoleChoices.UNKNOWN
    )
    reply_to = SmartForeignKey(
        'self',
        verbose_name='Ответ на сообщение',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replies',
    )
    text = models.TextField(verbose_name='Текст', blank=True, default='')
    message_type = models.CharField(max_length=8, choices=ChatSystemMessageTypeChoices, blank=True, default='')
    event_type = models.CharField(max_length=32, choices=ChatMessageEventChoices, blank=True, default='')

    objects = models.Manager()

    class Meta:
        verbose_name = 'Сообщение'
        verbose_name_plural = 'Сообщения'
        ordering = ['position']
        constraints = [
            SmartUniqueConstraint(fields=['room', 'position']),
            models.CheckConstraint(condition=models.Q(position__gt=0), name='chat_message_position_positive'),
            models.CheckConstraint(
                condition=models.Q(event_type='')
                | models.Q(kind='system', event_type__in=ChatMessageEventChoices.values),
                name='chat_message_event_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind='user', sender__isnull=False, message_type='')
                    | models.Q(
                        kind='system',
                        sender__isnull=True,
                        sender_role='unknown',
                        reply_to__isnull=True,
                        message_type__in=('info', 'warn', 'error', 'success'),
                    )
                ),
                name='chat_message_kind_valid',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.sender or "Система"} → room#{self.room_id}: {self.text[:50]}'


class ChatAttachment(TimeStampedModel):
    """Вложение к сообщению чата.

    Хранится в приватном S3-хранилище. Поддерживаемые форматы:
    - Изображения (≤ 5 МБ): JPEG, PNG, WEBP, GIF
    - Файлы (≤ 5 МБ): PDF, DOC/DOCX, XLS/XLSX, ZIP, RAR, TXT, CSV
    - Аудио (≤ 25 МБ): MP3, WAV, OGG, M4A, AAC, FLAC, OPUS, WEBM
    - Видео (≤ 25 МБ): MP4, MOV, AVI, WEBM

    attachment_type выставляется автоматически в сервисе на основе MIME-типа и расширения файла.
    """

    message = SmartForeignKey(
        ChatMessage, verbose_name='Сообщение', on_delete=models.CASCADE, related_name='attachments'
    )
    attachment_type = models.CharField(
        verbose_name='Тип вложения',
        max_length=8,
        choices=ChatAttachmentTypeChoices,
        default=ChatAttachmentTypeChoices.FILE,
        db_index=True,
    )
    file = models.FileField(
        verbose_name='Файл',
        storage=private_media_storage,
        upload_to=attachment_upload_to,
        max_length=512,
        validators=[validate_chat_attachment_extension],
    )
    original_name = models.CharField(verbose_name='Оригинальное имя файла', max_length=255)
    file_size = models.PositiveIntegerField(verbose_name='Размер файла (байт)')
    mime_type = models.CharField(verbose_name='MIME-тип', max_length=128, blank=True, default='')

    objects = models.Manager()

    class Meta:
        verbose_name = 'Вложение'
        verbose_name_plural = 'Вложения'
        ordering = ['created_at']

    def __str__(self) -> str:
        return f'{self.attachment_type}: {self.original_name}'

    @property
    def extension(self) -> str:
        return PurePosixPath(self.original_name).suffix.lstrip('.').lower()

    @classmethod
    def detect_type(cls, filename: str, mime_type: str = '') -> str:
        """Определяет тип вложения по MIME-типу и расширению файла"""

        ext = PurePosixPath(filename).suffix.lstrip('.').lower()
        if mime_type.lower().startswith('audio/') or ext in get_attachment_extensions(
            'CHAT_ATTACHMENT_AUDIO_EXTENSIONS'
        ):
            return ChatAttachmentTypeChoices.AUDIO
        if ext in get_attachment_extensions('CHAT_ATTACHMENT_IMAGE_EXTENSIONS'):
            return ChatAttachmentTypeChoices.IMAGE
        if ext in get_attachment_extensions('CHAT_ATTACHMENT_VIDEO_EXTENSIONS'):
            return ChatAttachmentTypeChoices.VIDEO
        return ChatAttachmentTypeChoices.FILE

    @classmethod
    def get_max_size_bytes(cls, attachment_type: str) -> int:
        """Возвращает максимальный размер в байтах для данного типа вложения"""

        if attachment_type in (ChatAttachmentTypeChoices.AUDIO, ChatAttachmentTypeChoices.VIDEO):
            return config.CHAT_ATTACHMENT_MEDIA_MAX_MB * 1024 * 1024
        return config.CHAT_ATTACHMENT_FILE_MAX_MB * 1024 * 1024
