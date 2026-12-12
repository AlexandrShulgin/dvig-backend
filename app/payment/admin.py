import logging

import re

from html import unescape

from django import forms
from django.urls import reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.utils.html import format_html

from payment import services
from common.admin import BaseModelAdmin, ReadOnlyModelAdmin
from payment.base import get_payment_provider, PaymentProviderError
from payment.models import (
    CardBrand,
    SavedCard,
    CardIssuer,
    CardProduct,
    OrderPayment,
    PaymentRefund,
    PaymentStatusChoices,
    PaymentProviderChoices,
)
from payment.status import PAYMENT_STATUS_VARIANTS

from unfold.enums import ActionVariant
from unfold.widgets import UnfoldAdminTextareaWidget
from unfold.decorators import action, display
from unfold.contrib.filters.admin import RangeNumericFilter, ChoicesDropdownFilter, AutocompleteSelectMultipleFilter


logger = logging.getLogger(__name__)

# Единый источник цвета статуса платежа — payment/status.py
PAYMENT_STATUS_LABELS = PAYMENT_STATUS_VARIANTS

# Провайдеры, для которых подходит ручное подтверждение получения денег
_MANUAL_CONFIRM_PROVIDERS = {
    PaymentProviderChoices.CARD_TRANSFER,
    PaymentProviderChoices.MANUAL,
    PaymentProviderChoices.EXTERNAL_PLATFORM,
}

_PAID_STATUSES = {PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED}


def _unwrap_reference_url(reference: str) -> str:
    # Старый редактор мог сохранить ссылку вместе с обёрткой Trix.
    if match := re.fullmatch(r'<div>([^<>]+)</div>', reference.strip()):
        url = unescape(match[1]).strip()
        if re.fullmatch(r'https?://[^\s<>]+', url):
            return url
    return reference


def user_has_pickup_payment_view(user, payment: OrderPayment | None = None) -> bool:
    if not getattr(user, 'is_active', False):
        return False

    from pickup.permissions import PickupPointPermission, get_user_pickup_points, has_pickup_point_permission

    if payment is None:
        return not user.is_superuser and get_user_pickup_points(user).exists()

    order = payment.order
    if not order.network_pickup_point_id:
        return False

    return has_pickup_point_permission(user, order.network_pickup_point, PickupPointPermission.ORDERS_VIEW)


def _fill_paid_fields(payment: OrderPayment, *, user=None) -> None:
    """Заполняет служебные поля оплаты перед model validation"""

    if payment.status not in _PAID_STATUSES:
        return

    now = timezone.now()
    if not payment.paid_at:
        payment.paid_at = now
    if not payment.paid_amount:
        payment.paid_amount = payment.amount or 0
    if user is not None and not payment.verified_by_id:
        payment.verified_by = user
    if user is not None and not payment.verified_at:
        payment.verified_at = now


class OrderPaymentAdminForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if reference := self.initial.get('external_reference'):
            self.initial['external_reference'] = _unwrap_reference_url(reference)

    class Meta:
        model = OrderPayment
        widgets = {'external_reference': UnfoldAdminTextareaWidget(attrs={'rows': 3})}
        # Явный список редактируемых полей — readonly-поля (paid_at, paid_amount и др.)
        # намеренно исключены, чтобы _fill_paid_fields мог их проставить в clean()
        # без конфликта с form._post_clean().
        fields = (
            'order',
            'provider',
            'payment_type',
            'status',
            'amount',
            'comment',
            'is_active',
            'external_reference',
            'provider_payment_id',
        )

    def clean(self):
        cleaned_data = super().clean()
        self.instance.status = cleaned_data.get('status', self.instance.status)
        self.instance.amount = cleaned_data.get('amount', self.instance.amount)
        # Проставляем paid_at / paid_amount на instance до того, как _post_clean
        # вызовет instance.full_clean() — иначе full_clean поднимет ValidationError
        # для paid_at, который нельзя прикрепить к форме (поле readonly).
        _fill_paid_fields(self.instance)
        return cleaned_data


@admin.register(OrderPayment)
class OrderPaymentAdmin(BaseModelAdmin):
    form = OrderPaymentAdminForm
    actions_submit_line = ['confirm_payment_received', 'refresh_yookassa_payment', 'open_external_refund']

    @action(description='Зафиксировать внешний возврат', icon='currency_exchange', permissions=['external_refund'])
    def open_external_refund(self, request, obj):
        from django.http import HttpResponseRedirect
        from django.core.exceptions import PermissionDenied

        if not self.has_external_refund_permission(request, obj):
            raise PermissionDenied
        url = reverse('admin:order_order_customer_return', args=(obj.order_id,))
        return HttpResponseRedirect(f'{url}?payment={obj.pk}&money_action=external')

    def has_external_refund_permission(self, request, obj=None):
        if isinstance(obj, (str, int)):
            obj = self.get_object(request, str(obj))
        return bool(
            obj
            and request.user.is_superuser
            and obj.provider != PaymentProviderChoices.YOOKASSA
            and obj.status in _PAID_STATUSES
        )

    list_display = (
        'id',
        'order',
        'provider',
        'payment_type',
        'status_badge',
        'amount',
        'paid_amount',
        'refunded_amount',
        'refunded_at',
        'verified_by',
        'created_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('order', AutocompleteSelectMultipleFilter),
        ('provider', ChoicesDropdownFilter),
        ('payment_type', ChoicesDropdownFilter),
        ('status', ChoicesDropdownFilter),
        ('amount', RangeNumericFilter),
        ('verified_by', AutocompleteSelectMultipleFilter),
    )
    list_select_related = ('order', 'order__city', 'order__customer', 'verified_by')
    autocomplete_fields = ('order', 'verified_by')
    search_fields = (
        'id',
        'order__number',
        'provider_payment_id',
        'external_reference',
        'verified_by__username',
        'verified_by__email',
    )
    readonly_fields = (
        'id',
        'created_at',
        'updated_at',
        'external_reference_display',
        'paid_amount',
        'refunded_amount',
        'paid_at',
        'refunded_at',
        'verified_by',
        'verified_at',
    )
    date_hierarchy = 'created_at'

    fieldsets = (
        (
            'Платёж',
            {
                'fields': (
                    ('order', 'is_active'),
                    ('provider', 'payment_type'),
                    ('status', 'amount'),
                    ('paid_amount', 'refunded_amount'),
                    ('paid_at', 'refunded_at'),
                    ('verified_by', 'verified_at'),
                    'comment',
                )
            },
        ),
        (
            'Ссылка / Внешний номер',
            {
                'fields': (
                    'external_reference_display',
                    'external_reference',
                    'provider_payment_id',
                ),
                'description': (
                    'Для ЮKassa ссылка сохраняется автоматически при создании платежа через API. '
                    'Для перевода на карту укажите номер или детали перевода.'
                ),
            },
        ),
        (
            'Служебное',
            {'fields': (('id', 'created_at', 'updated_at'),)},
        ),
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(*self.list_select_related)

        from pickup.permissions import get_user_pickup_points

        point_ids = get_user_pickup_points(request.user).values('pk')
        if not request.user.is_superuser and point_ids.exists():
            return queryset.filter(order__network_pickup_point_id__in=point_ids)

        if request.user.has_perm('payment.view_orderpayment'):
            return queryset

        return queryset.none()

    def has_module_permission(self, request):
        return super().has_module_permission(request) or user_has_pickup_payment_view(request.user)

    def has_view_permission(self, request, obj=None):
        if obj is not None and user_has_pickup_payment_view(request.user):
            return user_has_pickup_payment_view(request.user, obj)
        return super().has_view_permission(request, obj) or user_has_pickup_payment_view(request.user, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and user_has_pickup_payment_view(request.user):
            return user_has_pickup_payment_view(request.user, obj) and super().has_change_permission(request, obj)
        return super().has_change_permission(request, obj)

    def save_model(self, request, obj, form, change):
        """Автоматически проставляет paid_at при ручной установке статуса PAID/PARTIALLY_REFUNDED"""

        _fill_paid_fields(obj, user=request.user)
        super().save_model(request, obj, form, change)

    def get_changeform_initial_data(self, request):
        """Предзаполняет order и amount из GET-параметров (для кнопки «Создать платёж» в заказе)"""

        initial = super().get_changeform_initial_data(request)
        order_id = request.GET.get('order')
        if not order_id:
            return initial
        initial.setdefault('order', order_id)
        amount_str = request.GET.get('amount', '')
        if amount_str.isdigit():
            initial.setdefault('amount', int(amount_str))
        else:
            from order.models import Order

            try:
                total = Order.objects.values_list('total_snapshot', flat=True).get(pk=order_id)
                initial.setdefault('amount', total)
            except Order.DoesNotExist:
                pass
        return initial

    # ── Отображение ──────────────────────────────────────────────────────────

    @display(description='Статус', ordering='status', label=PAYMENT_STATUS_LABELS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    @admin.display(description='Ссылка / Детали перевода')
    def external_reference_display(self, obj):
        ref = _unwrap_reference_url(obj.external_reference or '')
        if not ref:
            return '—'
        if ref.startswith(('http://', 'https://')):
            return format_html(
                '<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>',
                url=ref,
            )
        return ref

    # ── Кнопки действий ──────────────────────────────────────────────────────

    @action(
        description='Подтвердить получение оплаты',
        icon='check_circle',
        variant=ActionVariant.SUCCESS,
    )
    def confirm_payment_received(self, request, obj: OrderPayment):
        """Ручное подтверждение оплаты для перевода на карту / MANUAL / внешней площадки."""
        if obj.status == PaymentStatusChoices.PAID:
            self.message_user(request, 'Платёж уже отмечен как оплаченный.', level=messages.WARNING)
            return redirect(request.path)

        try:
            obj.mark_paid_manually(verified_by=request.user)
        except Exception as exc:
            self.message_user(request, f'Ошибка при подтверждении оплаты: {exc}', level=messages.ERROR)
            return redirect(request.path)

        self.message_user(
            request,
            f'Оплата заказа #{obj.order.number} подтверждена.',
            level=messages.SUCCESS,
        )
        return redirect(request.path)

    @action(
        description='Обновить',
        icon='refresh',
        variant=ActionVariant.PRIMARY,
    )
    def refresh_yookassa_payment(self, request, obj: OrderPayment):
        if obj.provider != PaymentProviderChoices.YOOKASSA:
            self.message_user(request, 'Обновление доступно только для ЮKassa.', level=messages.WARNING)
            return redirect(request.path)
        if not obj.provider_payment_id:
            self.message_user(request, 'У платежа нет ID ЮKassa.', level=messages.ERROR)
            return redirect(request.path)

        try:
            state = get_payment_provider(obj.provider).fetch_payment(obj.provider_payment_id)
            payment = services.apply_provider_payment_state(state)
        except PaymentProviderError as exc:
            self.message_user(request, f'Не удалось обновить платёж: {exc}', level=messages.ERROR)
            return redirect(request.path)

        if payment is None:
            self.message_user(request, 'Платёж не найден после ответа ЮKassa.', level=messages.ERROR)
            return redirect(request.path)

        self.message_user(request, 'Данные платежа обновлены.', level=messages.SUCCESS)
        return redirect(request.path)

    # ── Видимость кнопок ─────────────────────────────────────────────────────

    def has_confirm_payment_received_permission(self, request, obj=None):
        if obj is None:
            return False
        return obj.provider in _MANUAL_CONFIRM_PROVIDERS and obj.status != PaymentStatusChoices.PAID

    def has_refresh_yookassa_payment_permission(self, request, obj=None):
        if obj is None:
            return False
        return obj.provider == PaymentProviderChoices.YOOKASSA and bool(obj.provider_payment_id)

    def get_actions_submit_line(self, request, object_id):
        actions = super().get_actions_submit_line(request, object_id)
        obj = self.get_object(request, object_id)
        if obj is None:
            return actions

        confirm_name = f'{self.model._meta.app_label}_{self.model._meta.model_name}_confirm_payment_received'
        refresh_name = f'{self.model._meta.app_label}_{self.model._meta.model_name}_refresh_yookassa_payment'

        if not self.has_confirm_payment_received_permission(request, obj):
            actions = [a for a in actions if a.action_name != confirm_name]
        if not self.has_refresh_yookassa_payment_permission(request, obj):
            actions = [a for a in actions if a.action_name != refresh_name]

        return actions


@admin.register(CardBrand)
class CardBrandAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'code')
    list_display_links = ('id', 'name')
    search_fields = ('name', 'code')
    ordering = ('name',)


@admin.register(CardProduct)
class CardProductAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'code')
    list_display_links = ('id', 'name')
    search_fields = ('name', 'code')
    ordering = ('name',)


@admin.register(CardIssuer)
class CardIssuerAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'country')
    list_display_links = ('id', 'name')
    search_fields = ('name', 'country')
    list_filter = ('country',)
    ordering = ('name',)


@admin.register(SavedCard)
class SavedCardAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'user',
        'provider',
        'brand',
        'last4',
        'issuer',
        'expires_display',
        'is_default',
        'is_active',
        'created_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('user', AutocompleteSelectMultipleFilter),
        ('provider', ChoicesDropdownFilter),
        ('brand', AutocompleteSelectMultipleFilter),
        'is_default',
        'is_active',
    )
    list_select_related = ('user', 'brand', 'issuer')
    search_fields = (
        '=id',
        'last4',
        'payment_method_id',
        'user__username',
        'user__email',
        'user__phone',
    )
    readonly_fields = (
        'id',
        'user',
        'provider',
        'brand',
        'last4',
        'expires_month',
        'expires_year',
        'is_default',
        'payment_method_id',
        'first6',
        'title',
        'product',
        'issuer',
        'created_at',
        'updated_at',
    )
    date_hierarchy = 'created_at'

    fieldsets = (
        (
            'Карта',
            {
                'fields': (
                    'user',
                    'provider',
                    ('brand', 'last4'),
                    ('expires_month', 'expires_year'),
                    ('is_default', 'is_active'),
                )
            },
        ),
        (
            'Реквизиты карты (от провайдера)',
            {
                'fields': (
                    'title',
                    'first6',
                    'product',
                    'issuer',
                ),
                'classes': ('collapse',),
            },
        ),
        (
            'Провайдер',
            {'fields': ('payment_method_id',)},
        ),
        (
            'Служебное',
            {'fields': (('id', 'created_at', 'updated_at'),)},
        ),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'brand', 'issuer', 'product')

    def has_add_permission(self, request):
        return False

    @display(description='Срок действия', ordering='expires_year')
    def expires_display(self, obj):
        return f'{obj.expires_month:02d}/{obj.expires_year}'


@admin.register(PaymentRefund)
class PaymentRefundAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'payment',
        'amount',
        'status',
        'external_reference',
        'recorded_by',
        'occurred_at',
        'updated_at',
    )
    list_filter = ('status',)
    search_fields = (
        'provider_refund_id',
        'payment__provider_payment_id',
        'external_reference',
        'payment__order__number',
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        fields = [field.name for field in self.model._meta.fields]
        if request.user.is_superuser and obj and obj.status == 'review' and not obj.provider_refund_id:
            fields.remove('provider_refund_id')
        return fields

    def save_model(self, request, obj, form, change):
        from django.db import transaction
        from django.core.exceptions import PermissionDenied

        from .tasks import process_refund_task

        if not request.user.is_superuser:
            raise PermissionDenied
        if 'provider_refund_id' in form.changed_data and obj.provider_refund_id:
            obj.status = 'pending'
            transaction.on_commit(lambda: process_refund_task.delay(obj.pk), robust=True)
        super().save_model(request, obj, form, change)
