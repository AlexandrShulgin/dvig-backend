"""Unfold-админка чатов.

Раздел «Чаты»:
- Список комнат с фильтрами по статусу, типу и обращению поддержки.
- Карточка комнаты: сообщения как read-only inline + форма ответа менеджера.
"""

from django import forms
from django.contrib import admin, messages
from django.db.models import Q, OuterRef, Prefetch, Subquery
from django.shortcuts import redirect
from django.utils.html import format_html, format_html_join
from django.core.exceptions import PermissionDenied
from django.template.defaultfilters import filesizeformat

from common.admin import BaseModelAdmin, ReadOnlyTabularInlineModelAdmin

from . import services
from .models import (
    ChatRoom,
    ChatMessage,
    ChatAttachment,
    ChatSupportRequest,
    ChatRoomTypeChoices,
    ChatRoomStatusChoices,
    ChatSupportRequestStatusChoices,
)

from unfold.widgets import UnfoldAdminTextareaWidget
from unfold.decorators import display
from unfold.contrib.filters.admin import ChoicesDropdownFilter, AutocompleteSelectMultipleFilter


ROOM_STATUS_LABELS = {
    ChatRoomStatusChoices.OPEN: 'success',
    ChatRoomStatusChoices.CLOSED: 'danger',
}

ROOM_TYPE_LABELS = {
    'seller_customer': 'primary',
    'support': 'warning',
    'ai': 'info',
}

SUPPORT_STATUS_LABELS = {
    ChatSupportRequestStatusChoices.REQUESTED: 'warning',
    ChatSupportRequestStatusChoices.IN_PROGRESS: 'info',
    ChatSupportRequestStatusChoices.CLOSED: 'success',
}


def render_attachment_preview(attachment: ChatAttachment):
    """Рисует безопасный предпросмотр вложения для админки"""

    if not attachment.file:
        return '—'

    url = attachment.file.url
    file_info = format_html(
        '<div style="margin-top:6px">'
        '<a href="{}" target="_blank" rel="noopener" download '
        'style="font-weight:600;text-decoration:underline">{}</a>'
        '<span style="margin-left:8px;opacity:.7">{}</span>'
        '</div>',
        url,
        attachment.original_name,
        filesizeformat(attachment.file_size),
    )

    if attachment.attachment_type == 'image':
        media = format_html(
            '<a href="{}" target="_blank" rel="noopener">'
            '<img src="{}" alt="{}" loading="lazy" '
            'style="display:block;max-width:220px;max-height:160px;object-fit:contain;border-radius:8px" />'
            '</a>',
            url,
            url,
            attachment.original_name,
        )
    elif attachment.attachment_type == 'video':
        media = format_html(
            '<video controls preload="metadata" style="display:block;width:360px;max-width:100%;max-height:240px">'
            '<source src="{}" type="{}">Видео не поддерживается браузером.</video>',
            url,
            attachment.mime_type,
        )
    elif attachment.attachment_type == 'audio':
        media = format_html(
            '<audio controls preload="metadata" style="display:block;width:360px;max-width:100%">'
            '<source src="{}" type="{}">Аудио не поддерживается браузером.</audio>',
            url,
            attachment.mime_type,
        )
    else:
        media = format_html('<span aria-hidden="true" style="font-size:28px">{}</span>', '📎')

    return format_html('<div style="min-width:220px;padding:4px 0">{}{}</div>', media, file_info)


class SupportRequestFilter(admin.SimpleListFilter):
    """Быстрые очереди обращений поддержки для списка комнат"""

    title = 'Обращения поддержки'
    parameter_name = 'support_request'

    def lookups(self, request, model_admin):
        return (
            ('requested', 'Ожидают сотрудника'),
            ('mine', 'Мои обращения'),
            ('in_progress', 'Все в работе'),
            ('active', 'Все активные'),
            ('closed', 'Есть закрытые'),
            ('none', 'Без активного обращения'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        active_statuses = (
            ChatSupportRequestStatusChoices.REQUESTED,
            ChatSupportRequestStatusChoices.IN_PROGRESS,
        )
        if value == 'requested':
            return queryset.filter(support_requests__status=ChatSupportRequestStatusChoices.REQUESTED).distinct()
        if value == 'mine':
            return queryset.filter(
                support_requests__status=ChatSupportRequestStatusChoices.IN_PROGRESS,
                support_requests__assignee=request.user,
            ).distinct()
        if value == 'in_progress':
            return queryset.filter(support_requests__status=ChatSupportRequestStatusChoices.IN_PROGRESS).distinct()
        if value == 'active':
            return queryset.filter(support_requests__status__in=active_statuses).distinct()
        if value == 'closed':
            return queryset.filter(support_requests__status=ChatSupportRequestStatusChoices.CLOSED).distinct()
        if value == 'none':
            return queryset.exclude(support_requests__status__in=active_statuses).distinct()
        return queryset


class ReplyMessageForm(forms.Form):
    """Форма ответа менеджера в чате"""

    text = forms.CharField(
        label='Ответить',
        widget=UnfoldAdminTextareaWidget(attrs={'rows': 3, 'placeholder': 'Текст сообщения...'}),
        min_length=1,
        max_length=10000,
    )


class ChatAttachmentInline(ReadOnlyTabularInlineModelAdmin):
    """Read-only инлайн вложений сообщения"""

    model = ChatAttachment
    fields = ('attachment_type', 'attachment_preview', 'mime_type', 'created_at')
    readonly_fields = fields
    ordering = ('created_at',)

    @admin.display(description='Предпросмотр и скачивание')
    def attachment_preview(self, obj):
        return render_attachment_preview(obj)

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ChatMessageInline(ReadOnlyTabularInlineModelAdmin):
    """Read-only инлайн сообщений комнаты"""

    model = ChatMessage
    fields = ('sender', 'message_preview', 'attachments_preview', 'kind', 'created_at')
    readonly_fields = fields
    ordering = ('-position',)
    show_change_link = True
    per_page = 30
    tab = True

    def get_queryset(self, request):
        attachments = ChatAttachment.objects.order_by('created_at')
        return (
            super()
            .get_queryset(request)
            .select_related('sender')
            .prefetch_related(Prefetch('attachments', queryset=attachments))
        )

    @admin.display(description='Сообщение')
    def message_preview(self, obj):
        return obj.text or '—'

    @admin.display(description='Вложения')
    def attachments_preview(self, obj):
        attachments = list(obj.attachments.all())
        if not attachments:
            return '—'
        separator = format_html(
            '<div style="{}"></div>',
            'border-top:1px solid rgba(127,127,127,.2);margin-top:8px;padding-top:8px',
        )
        return format_html_join(
            separator,
            '{}',
            ((render_attachment_preview(attachment),) for attachment in attachments),
        )

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ChatSupportRequestInline(ReadOnlyTabularInlineModelAdmin):
    """История вызовов поддержки в комнате"""

    model = ChatSupportRequest
    fields = ('id', 'status', 'requested_by', 'assignee', 'taken_at', 'closed_by', 'closed_at', 'created_at')
    readonly_fields = fields
    ordering = ('-created_at',)
    per_page = 10
    tab = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('requested_by', 'assignee', 'closed_by')

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ChatRoom)
class ChatRoomAdmin(BaseModelAdmin):
    """Список и карточка диалога"""

    # Чат — plain text, не WYSIWYG
    formfield_overrides = {}  # type: ignore[assignment]
    change_form_after_template = 'admin/chat/chatroom/reply_form.html'

    list_display = (
        'id',
        'display_customer',
        'seller',
        'display_last_message',
        'display_room_type',
        'display_status',
        'display_support_status',
        'display_support_assignee',
        'order',
        'product',
        'last_message_at',
    )
    list_filter = (
        ('status', ChoicesDropdownFilter),
        ('room_type', ChoicesDropdownFilter),
        ('customer', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        SupportRequestFilter,
    )
    list_select_related = ('customer', 'seller', 'order', 'order__city', 'order__customer', 'product', 'product__brand')
    search_fields = ('customer__email', 'customer__username', 'seller__name', 'messages__text', 'id')
    ordering = ('-last_message_at', '-created_at')
    list_per_page = 50
    readonly_fields = (
        'id',
        'created_at',
        'updated_at',
        'last_message_at',
        'customer',
        'seller',
        'order',
        'product',
        'room_type',
    )
    inlines = [ChatMessageInline, ChatSupportRequestInline]

    fieldsets = (
        (
            'Комната',
            {
                'fields': (
                    ('id', 'status'),
                    ('room_type',),
                    ('customer', 'seller'),
                    ('order', 'product'),
                    ('last_message_at', 'created_at', 'updated_at'),
                )
            },
        ),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related(*self.list_select_related)
        last_message = ChatMessage.objects.filter(room_id=OuterRef('pk')).order_by('-position')
        active_support_requests = ChatSupportRequest.objects.filter(
            status__in=(
                ChatSupportRequestStatusChoices.REQUESTED,
                ChatSupportRequestStatusChoices.IN_PROGRESS,
            )
        ).select_related('assignee', 'requested_by')
        return qs.prefetch_related(
            Prefetch('support_requests', queryset=active_support_requests, to_attr='active_support_requests')
        ).annotate(
            last_message_text=Subquery(last_message.values('text')[:1]),
        )

    @display(description='Покупатель')
    def display_customer(self, obj):
        return str(obj.customer)

    @display(description='Последнее сообщение')
    def display_last_message(self, obj):
        text = obj.last_message_text or ''
        return text[:80] + '…' if len(text) > 80 else text or '—'

    @display(description='Тип', label=ROOM_TYPE_LABELS)
    def display_room_type(self, obj):
        return obj.room_type

    @display(description='Статус', label=ROOM_STATUS_LABELS)
    def display_status(self, obj):
        return obj.status

    @display(description='Поддержка', label=SUPPORT_STATUS_LABELS)
    def display_support_status(self, obj):
        support_request = obj.active_support_requests[0] if obj.active_support_requests else None
        return support_request.status if support_request else None

    @display(description='Исполнитель')
    def display_support_assignee(self, obj):
        support_request = obj.active_support_requests[0] if obj.active_support_requests else None
        return support_request.assignee if support_request and support_request.assignee_id else '—'

    def has_add_permission(self, request):
        return False

    def can_reply_as_seller(self, request, obj):
        return bool(
            obj
            and self.has_change_permission(request, obj)
            and obj.room_type == ChatRoomTypeChoices.SELLER_CUSTOMER
            and services.get_sender_role(room=obj, sender=request.user) == 'seller'
        )

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        """Показывает и обрабатывает компактную форму ответа менеджера"""

        if request.method == 'POST' and object_id and '_take_support' in request.POST:
            obj = self.get_object(request, object_id)
            if obj is not None:
                try:
                    services.take_support_request(room=obj, assignee=request.user)
                    self.message_user(request, 'Обращение взято в работу', level=messages.SUCCESS)
                except (PermissionError, ValueError) as exc:
                    self.message_user(request, f'Ошибка: {exc}', level=messages.ERROR)
            return redirect(request.path)

        if request.method == 'POST' and object_id and '_close_support' in request.POST:
            obj = self.get_object(request, object_id)
            if obj is not None:
                try:
                    services.close_support_request(room=obj, closed_by=request.user)
                    self.message_user(request, 'Обращение закрыто', level=messages.SUCCESS)
                except (PermissionError, ValueError) as exc:
                    self.message_user(request, f'Ошибка: {exc}', level=messages.ERROR)
            return redirect(request.path)

        if request.method == 'POST' and object_id and ('_reply' in request.POST or '_reply_as_seller' in request.POST):
            obj = self.get_object(request, object_id)
            if obj is not None and not self.has_change_permission(request, obj):
                raise PermissionDenied
            if '_reply_as_seller' in request.POST and not self.can_reply_as_seller(request, obj):
                raise PermissionDenied
            form = ReplyMessageForm(request.POST)
            if obj is not None and form.is_valid():
                text = form.cleaned_data['text']
                try:
                    services.send_message(room=obj, sender=request.user, text=text)
                    self.message_user(request, 'Ответ отправлен', level=messages.SUCCESS)
                except Exception as exc:
                    self.message_user(request, f'Ошибка: {exc}', level=messages.ERROR)
            else:
                self.message_user(request, 'Некорректный текст ответа', level=messages.WARNING)
            return redirect(request.path)

        extra_context = extra_context or {}
        extra_context['reply_form'] = ReplyMessageForm()
        support_request = None
        obj = None
        if object_id:
            obj = self.get_object(request, object_id)
            if obj is not None:
                support_request = services.get_active_support_request(obj)
        extra_context['can_reply_as_seller'] = self.can_reply_as_seller(request, obj)
        extra_context['support_request'] = support_request
        extra_context['can_take_support'] = bool(
            support_request and support_request.status == ChatSupportRequestStatusChoices.REQUESTED
        )
        extra_context['can_close_support'] = bool(
            support_request
            and support_request.status == ChatSupportRequestStatusChoices.IN_PROGRESS
            and (support_request.assignee_id == request.user.pk or request.user.is_superuser)
        )
        extra_context['can_reply_as_support'] = bool(
            support_request
            and support_request.status == ChatSupportRequestStatusChoices.IN_PROGRESS
            and support_request.assignee_id == request.user.pk
        )
        return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(ChatMessage)
class ChatMessageAdmin(BaseModelAdmin):
    """Читабельный список всех сообщений (без изменения)."""

    list_display = ('id', 'room', 'sender', 'text_preview', 'kind', 'created_at')
    list_select_related = ('room', 'sender', 'reply_to')
    search_fields = ('sender__email', 'text', 'room__id')
    ordering = ('-created_at',)
    readonly_fields = (
        'id',
        'room',
        'sender',
        'sender_role',
        'position',
        'message_type',
        'reply_to',
        'text',
        'kind',
        'created_at',
        'updated_at',
    )
    inlines = [ChatAttachmentInline]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @display(description='Текст')
    def text_preview(self, obj):
        return obj.text


@admin.register(ChatAttachment)
class ChatAttachmentAdmin(BaseModelAdmin):
    """Список вложений."""

    list_display = ('id', 'message', 'attachment_type', 'original_name', 'file_size', 'created_at')
    list_select_related = ('message',)
    list_filter = (('attachment_type', ChoicesDropdownFilter),)
    search_fields = ('original_name', 'message__id')
    ordering = ('-created_at',)
    readonly_fields = (
        'id',
        'message',
        'attachment_type',
        'file',
        'original_name',
        'file_size',
        'mime_type',
        'created_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
