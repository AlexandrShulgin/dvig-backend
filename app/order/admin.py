import logging

from django.conf import settings
from django.urls import reverse
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.utils.html import format_html
from django.forms.models import BaseInlineFormSet

from common.admin import related_count, BaseModelAdmin, BaseTabularInline
from payment.status import PAYMENT_STATUS_VARIANTS
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
from fulfillment.services import STATUS_VARIANTS as FULFILLMENT_STATUS_VARIANTS

from .models import (
    Order,
    OrderItem,
    OrderSource,
    OrderDocument,
    OrderCargoPlace,
    OrderStatusChoices,
    DeliveryTypeChoices,
    OrderItemStatusChoices,
    CARRIER_DELIVERY_METHODS,
)
from .status import ORDER_STATUS_VARIANTS
from .admin_issue import OrderIssueAdminMixin
from .admin_returns import OrderReturnAdminMixin

from unfold.admin import TabularInline
from unfold.enums import ActionVariant
from unfold.utils import display_for_label
from unfold.sections import TableSection
from unfold.decorators import action, display
from unfold.contrib.filters.admin import (
    RangeNumericFilter,
    RangeDateTimeFilter,
    ChoicesDropdownFilter,
    AutocompleteSelectMultipleFilter,
)


logger = logging.getLogger(__name__)


class NonZeroAmountFilter(admin.SimpleListFilter):
    field_name = None

    def lookups(self, request, model_admin):
        return (('yes', 'Да'), ('no', 'Нет'))

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(**{f'{self.field_name}__gt': 0})
        if self.value() == 'no':
            return queryset.filter(**{self.field_name: 0})
        return queryset


class PaidAssemblyFilter(NonZeroAmountFilter):
    title = 'Платная сборка'
    parameter_name = 'paid_assembly'
    field_name = 'assembly_price_snapshot'


class PaidDeliveryFilter(NonZeroAmountFilter):
    title = 'Платная доставка'
    parameter_name = 'paid_delivery'
    field_name = 'delivery_price_snapshot'


# Статусы заказа, после которых позиции не редактируются
ORDER_STATUS_LOCKED = frozenset(
    {
        OrderStatusChoices.READY_FOR_PICKUP,
        OrderStatusChoices.READY_TO_SHIP,
        OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        OrderStatusChoices.COMPLETED,
        OrderStatusChoices.CANCELED,
    }
)


def user_has_pickup_order_view(user, order: Order | None = None) -> bool:
    """Проверяет read-only доступ сотрудника ПВЗ к клиентскому заказу"""

    from pickup.permissions import PickupPointPermission, get_user_pickup_points, has_pickup_point_permission

    if not getattr(user, 'is_active', False):
        return False
    if order is None:
        return get_user_pickup_points(user).exists()
    if not order.network_pickup_point_id:
        return False

    return has_pickup_point_permission(user, order.network_pickup_point, PickupPointPermission.ORDERS_VIEW)


def user_has_pickup_order_scope(user) -> bool:
    """Пользователь привязан к ПВЗ и должен видеть только свои заказы"""

    if not getattr(user, 'is_active', False) or user.is_superuser:
        return False

    from pickup.permissions import get_user_pickup_points

    return get_user_pickup_points(user).exists()


def user_can_add_pickup_order_document(user, order: Order | None = None) -> bool:
    """Проверяет право сотрудника ПВЗ добавлять документы к заказу"""

    from pickup.permissions import PickupPointPermission, has_pickup_point_permission

    if not getattr(user, 'is_active', False) or order is None or not order.network_pickup_point_id:
        return False

    return any(
        has_pickup_point_permission(user, order.network_pickup_point, permission)
        for permission in (
            PickupPointPermission.ORDERS_RECEIVE,
            PickupPointPermission.ORDERS_ISSUE,
            PickupPointPermission.ORDERS_REJECT_ITEM,
        )
    )


# Единый источник цвета статуса заказа — order/status.py (используется и в шаблонах)
ORDER_STATUS_LABELS = ORDER_STATUS_VARIANTS
ORDER_ITEM_STATUS_LABELS = {
    OrderItemStatusChoices.PENDING: 'warning',
    OrderItemStatusChoices.CONFIRMED: 'success',
    OrderItemStatusChoices.REJECTED: 'danger',
    OrderItemStatusChoices.CANCELED: 'danger',
}
DELIVERY_METHOD_LABELS = {
    DeliveryTypeChoices.PICKUP_POINT: 'primary',
    DeliveryTypeChoices.NETWORK_PICKUP_POINT: 'success',
    DeliveryTypeChoices.TRANSPORT_COMPANY: 'info',
    DeliveryTypeChoices.CITY_COURIER: 'info',
}
# Единый источник цвета статуса платежа — payment/status.py
PAYMENT_STATUS_LABELS = PAYMENT_STATUS_VARIANTS
# Единый источник цвета статуса единицы — fulfillment/services.py (STATUS_VARIANTS)
FULFILLMENT_STATUS_LABELS = FULFILLMENT_STATUS_VARIANTS


def format_money(value: int | None) -> str:
    return f'{int(value or 0):,} руб.'.replace(',', ' ')


def order_has_locked_payment(order: Order) -> bool:
    """Есть ли у заказа платёж, после которого нельзя менять денежные условия"""

    from payment.models import PaymentStatusChoices

    return order.payments.filter(is_active=True).exclude(status=PaymentStatusChoices.CANCELED).exists()


@admin.register(OrderSource)
class OrderSourceAdmin(BaseModelAdmin):
    list_display = ('name', 'code', 'order_count', 'is_active', 'created_at')
    search_fields = ('name', 'code')
    readonly_fields = ('id', 'created_at', 'updated_at')

    fieldsets = (
        (None, {'fields': ('name', 'code', 'is_active')}),
        ('Служебное', {'fields': (('id', 'created_at', 'updated_at'),)}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(order_total=related_count(Order, 'source_id'))

    @admin.display(description='Заказов', ordering='order_total')
    def order_count(self, obj):
        count = getattr(obj, 'order_total', 0)
        if not count:
            return '—'
        url = reverse('admin:order_order_changelist') + f'?source__id__exact={obj.pk}'
        return format_html('<a href="{}">{}</a>', url, count)


class OrderItemInline(BaseTabularInline):
    tab = True
    model = OrderItem
    fields = (
        'product',
        'warehouse',
        'quantity',
        'retail_price_snapshot',
        'discount_snapshot',
        'wholesale_price_snapshot',
        'total_display',
        'status',
        'reject_reason',
    )
    readonly_fields = ('retail_price_snapshot', 'wholesale_price_snapshot', 'total_display', 'status', 'reject_reason')
    autocomplete_fields = ('product', 'warehouse')
    autocomplete_depends_on = {
        'warehouse': ('product', 'stock_items__product'),
    }
    extra = 1
    show_change_link = True

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if request.user.is_superuser:
            return fields
        return tuple(field for field in fields if field != 'wholesale_price_snapshot')

    def has_view_permission(self, request, obj=None):
        if super().has_view_permission(request, obj):
            return True
        if obj is None:
            return user_has_pickup_order_view(request.user)
        return user_has_pickup_order_view(request.user, obj)

    @staticmethod
    def _items_are_locked(obj) -> bool:
        return obj is not None and (obj.status in ORDER_STATUS_LOCKED or order_has_locked_payment(obj))

    def has_change_permission(self, request, obj=None):
        # Сотрудники ПВЗ - только просмотр позиций заказа
        if user_has_pickup_order_scope(request.user):
            return False
        return super().has_change_permission(request, obj) and not self._items_are_locked(obj)

    def has_add_permission(self, request, obj=None):
        if user_has_pickup_order_scope(request.user):
            return False
        return super().has_add_permission(request, obj) and not self._items_are_locked(obj)

    def has_delete_permission(self, request, obj=None):
        if user_has_pickup_order_scope(request.user):
            return False
        return super().has_delete_permission(request, obj) and not self._items_are_locked(obj)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product', 'product__brand', 'warehouse')

    @display(description='Сумма')
    def total_display(self, obj):
        if obj.retail_price_snapshot is None or obj.quantity is None:
            return '-'
        return format_money(max(obj.retail_price_snapshot - obj.discount_snapshot, 0) * obj.quantity)


class FulfillmentUnitInline(TabularInline):
    tab = True
    model = FulfillmentUnit
    fields = ('product', 'unit_number', 'status', 'return_reason_type', 'comment', 'return_action')
    readonly_fields = ('product', 'unit_number', 'return_action')
    can_delete = False
    extra = 0
    max_num = 0
    fk_name = 'order'
    show_change_link = True

    def has_add_permission(self, request, obj):
        return False

    def has_change_permission(self, request, obj=None):
        # Сотрудники ПВЗ - только просмотр; возврат оформляется кнопкой return_action
        if user_has_pickup_order_scope(request.user):
            return False
        if not super().has_change_permission(request, obj):
            return False
        return obj is None or obj.status not in ORDER_STATUS_LOCKED

    def has_view_permission(self, request, obj=None):
        if super().has_view_permission(request, obj):
            return True
        if obj is None:
            return user_has_pickup_order_view(request.user)
        return user_has_pickup_order_view(request.user, obj)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product', 'product__brand', 'order_item')

    @admin.display(description='Возврат')
    def return_action(self, obj):
        from fulfillment.returns import CUSTOMER_RETURN_STATUSES

        if not obj.pk or obj.status not in CUSTOMER_RETURN_STATUSES:
            return '—'
        url = reverse('admin:order_order_customer_return', args=(obj.order_id,)) + f'?unit={obj.pk}'
        return format_html('<a class="button" href="{}">Оформить возврат</a>', url)


class OrderCargoPlaceInline(TabularInline):
    tab = True
    model = OrderCargoPlace
    fields = ('number', 'length_cm', 'width_cm', 'height_cm', 'weight_kg')
    can_delete = True
    extra = 0

    def has_add_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        return () if request.user.is_superuser else self.fields

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) or user_has_pickup_order_view(request.user, obj)


class OrderDocumentInlineFormSet(BaseInlineFormSet):
    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop('request', None)
        super().__init__(*args, **kwargs)
        if self.request is None or self.request.user.is_superuser:
            return

        for form in self.forms:
            if not form.instance.pk:
                continue
            for field_name in ('document_type', 'file', 'comment', 'uploaded_by'):
                if field_name in form.fields:
                    form.fields[field_name].disabled = True


class OrderDocumentInline(TabularInline):
    tab = True
    model = OrderDocument
    formset = OrderDocumentInlineFormSet
    fields = ('document_type', 'file', 'comment', 'uploaded_by', 'created_at')
    readonly_fields = ('uploaded_by', 'created_at')
    extra = 1

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) or user_has_pickup_order_view(request.user, obj)

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request, obj) or user_can_add_pickup_order_document(request.user, obj)

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)

        class RequestFormSet(formset):
            def __init__(self, *args, **formset_kwargs):
                formset_kwargs['request'] = request
                super().__init__(*args, **formset_kwargs)

        return RequestFormSet

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


class OrderFulfillmentUnitsSection(TableSection):
    verbose_name = 'Единицы выполнения'
    related_name = 'fulfillment_units'
    fields = ['product', 'supplier_display', 'unit_number', 'status_display', 'comment']
    height = 360

    @display(description='Поставщик')
    def supplier_display(self, unit: FulfillmentUnit):
        return unit.warehouse or '—'

    @display(description='Статус', label=FULFILLMENT_STATUS_LABELS)
    def status_display(self, unit: FulfillmentUnit):
        return display_for_label((unit.status, unit.get_status_display()), '-', FULFILLMENT_STATUS_LABELS)


@admin.register(Order)
class OrderAdmin(OrderReturnAdminMixin, OrderIssueAdminMixin, BaseModelAdmin):
    change_form_template = 'admin/order/order/change_form.html'
    actions = ('hard_delete_selected_orders',)
    actions_list = ['open_statistics']
    actions_detail = ['open_issue_page', 'open_customer_return']
    actions_submit_line = [
        'create_cdek_shipment',
        'create_payment',
        'mark_ready_to_ship',
        'issue_order',
        'ship_order',
        'complete_delivery',
        'transport_no_show',
        'cancel_order',
    ]
    change_form_after_template = 'admin/order/issue_blocked_reason.html'

    list_display = (
        # 'id',
        'number',
        'status_badge',
        'customer',
        # 'seller',
        # 'city',
        'delivery_method_badge',
        'transport_company_badge',
        'tracking_number',
        'payment_status_badge',
        'item_count',
        'total_snapshot_display',
        'created_at',
    )
    list_display_links = ('number',)

    list_filter = (
        ('customer', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('city', AutocompleteSelectMultipleFilter),
        ('store', AutocompleteSelectMultipleFilter),
        ('network_pickup_point', AutocompleteSelectMultipleFilter),
        ('source', AutocompleteSelectMultipleFilter),
        ('delivery_method', ChoicesDropdownFilter),
        ('transport_company_code', ChoicesDropdownFilter),
        ('status', ChoicesDropdownFilter),
        PaidAssemblyFilter,
        PaidDeliveryFilter,
        ('total_snapshot', RangeNumericFilter),
        ('created_at', RangeDateTimeFilter),
        'is_active',
    )
    list_select_related = (
        'customer',
        'seller',
        'city',
        'store',
        'network_pickup_point',
        'source',
    )
    autocomplete_fields = (
        'customer',
        'seller',
        'city',
        'store',
        'network_pickup_point',
        'source',
        'carrier_pickup_point',
    )
    autocomplete_depends_on = {
        # network_pickup_point умышленно НЕ зависит от city: сетевой ПВЗ
        # выбирается из полного списка независимо от выбранного города заказа.
        'store': ('seller', 'seller_branch__seller'),
    }

    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'number',
        'comment',
        'customer__username',
        'customer__first_name',
        'customer__last_name',
        'customer__phone',
        'customer__email',
    )
    readonly_fields = (
        'id',
        'created_at',
        'updated_at',
        'ready_at',
        'transferred_to_delivery_at',
        'completed_at',
        'subtotal_snapshot',
        'total_snapshot',
        'public_order_url_display',
        'payment_status_display',
        'carrier_request_started_at',
    )
    inlines = (OrderItemInline, FulfillmentUnitInline, OrderCargoPlaceInline, OrderDocumentInline)
    list_sections = [OrderFulfillmentUnitsSection]
    list_sections_classes = 'grid-cols-1'
    list_fullwidth = True
    list_horizontal_scrollbar_top = True
    list_per_page = 50

    conditional_fields = {
        'store': "delivery_method == 'pickup_point'",
        # 'network_pickup_point': "delivery_method == 'network_pickup_point'",
        'transport_company_code': "delivery_method == 'transport_company' || delivery_method == 'city_courier'",
        'tracking_number': "delivery_method == 'transport_company' || delivery_method == 'city_courier'",
        'delivery_address': "delivery_method == 'transport_company' || delivery_method == 'city_courier'",
    }

    def get_urls(self):
        from django.urls import path

        from .admin_statistics import OrderStatisticsView

        custom = [
            path(
                'statistics/',
                self.admin_site.admin_view(OrderStatisticsView.as_view(model_admin=self)),
                name='order_order_statistics',
            ),
            path(
                '<int:order_id>/complete-delivery/',
                self.admin_site.admin_view(self.complete_delivery_view),
                name='order_order_complete_delivery',
            ),
        ]
        return custom + super().get_urls()

    @action(description='Создать накладную CDEK', permissions=['create_cdek_shipment'])
    def create_cdek_shipment(self, request, obj):
        obj = self._resolve_order(request, obj)
        if not self.has_create_cdek_shipment_permission(request, obj):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied
        from django.db import transaction

        from transport_companies.cdek.tasks import create_cdek_shipment_task

        transaction.on_commit(lambda: create_cdek_shipment_task.delay(obj.pk))
        self.message_user(request, 'Создание накладной поставлено в очередь')
        return redirect(request.path)

    def has_create_cdek_shipment_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        return bool(
            obj
            and request.user.is_superuser
            and obj.transport_company_code == 'cdek'
            and obj.delivery_quote_confirmed
            and obj.tariff_code
            and obj.cargo_places.exists()
            and not obj.carrier_request_started_at
            and not obj.tracking_number
            and obj.status == OrderStatusChoices.READY_TO_SHIP
        )

    @action(description='Статистика', icon='monitoring', variant=ActionVariant.PRIMARY, permissions=['statistics'])
    def open_statistics(self, request):
        return redirect(reverse('admin:order_order_statistics'))

    def has_statistics_permission(self, request):
        return request.user.is_superuser

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        if not request.user.is_superuser:
            actions.pop('hard_delete_selected_orders', None)
        return actions

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        if request.user.is_superuser:
            deleted_objects.extend(protected)
            protected = []
        return deleted_objects, model_count, perms_needed, protected

    def delete_model(self, request, obj):
        from order.services import hard_delete_orders

        hard_delete_orders([obj.pk])

    def delete_view(self, request, object_id, extra_context=None):
        from order.services import OrderHardDeleteError

        try:
            return super().delete_view(request, object_id, extra_context)
        except OrderHardDeleteError as exc:
            self.message_user(request, '; '.join(exc.messages), level=messages.ERROR)
            return redirect(reverse('admin:order_order_change', args=[object_id]))

    @admin.action(description='Полностью удалить выбранные заказы')
    def hard_delete_selected_orders(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(
                request,
                'Полное удаление заказов доступно только суперпользователю',
                level=messages.ERROR,
            )
            return

        from order.services import hard_delete_orders, OrderHardDeleteError

        try:
            deleted_count = hard_delete_orders(queryset.values_list('pk', flat=True))
        except OrderHardDeleteError as exc:
            self.message_user(request, '; '.join(exc.messages), level=messages.ERROR)
            return

        self.message_user(request, f'Полностью удалено заказов: {deleted_count}', level=messages.SUCCESS)

    def get_changeform_initial_data(self, request):
        from constance import config

        initial = super().get_changeform_initial_data(request)
        if config.DEFAULT_ORDER_SELLER_ID:
            initial.setdefault('seller', config.DEFAULT_ORDER_SELLER_ID)
        if config.DEFAULT_ORDER_CITY_ID:
            initial.setdefault('city', config.DEFAULT_ORDER_CITY_ID)
        initial.setdefault('delivery_method', DeliveryTypeChoices.NETWORK_PICKUP_POINT)
        return initial

    @staticmethod
    def _flatten_fieldset_field_names(fieldsets) -> list[str]:
        """Собирает плоский список имён полей из структуры fieldsets"""

        names: list[str] = []
        for _title, options in fieldsets:
            for row in options.get('fields', ()):
                if isinstance(row, (tuple, list)):
                    names.extend(row)
                else:
                    names.append(row)
        return names

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None:
            return fields
        fields = (*fields, 'number', 'customer', 'seller', 'network_pickup_point', 'confirmed_at', 'canceled_at')

        if order_has_locked_payment(obj):
            fields = (*fields, 'delivery_price_snapshot', 'assembly_price_snapshot', 'pickup_price_snapshot')

        # Сотрудники ПВЗ работают с заказом только на просмотр: все поля формы —
        # read-only. Рабочие действия (приёмка/выдача) выполняются через кнопки со
        # своими правами и не зависят от редактирования полей заказа.
        if user_has_pickup_order_scope(request.user):
            names = self._flatten_fieldset_field_names(self.get_fieldsets(request, obj))
            fields = tuple(dict.fromkeys((*fields, *names)))

        return fields

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change, **kwargs)
        status_field = form.base_fields.get('status')
        if status_field and (obj is None or obj.status != OrderStatusChoices.COMPLETED):
            status_field.choices = [
                choice for choice in status_field.choices if choice[0] != OrderStatusChoices.COMPLETED
            ]
        return form

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None:
            return fieldsets

        # На форме создания скрываем «Ссылку для клиента»: номера заказа ещё нет
        hidden = {'public_order_url_display'}
        cleaned = []
        for title, options in fieldsets:
            rows = []
            for row in options['fields']:
                if isinstance(row, (tuple, list)):
                    filtered = tuple(field for field in row if field not in hidden)
                    if filtered:
                        rows.append(filtered)
                elif row not in hidden:
                    rows.append(row)
            cleaned.append((title, {**options, 'fields': tuple(rows)}))
        return cleaned

    fieldsets = (
        (
            'Основное',
            {
                'fields': (
                    ('number', 'status', 'source'),
                    ('customer', 'seller'),
                )
            },
        ),
        (
            'Доставка',
            {
                'classes': ('tab',),
                'fields': (
                    ('city', 'delivery_method'),
                    'store',
                    'network_pickup_point',
                    ('transport_company_code', 'tracking_number'),
                    'delivery_address',
                    ('recipient_name', 'recipient_phone'),
                    ('carrier_pickup_point', 'tariff_code'),
                ),
            },
        ),
        (
            'Стоимость и оплата',
            {
                'classes': ('tab',),
                'fields': (
                    ('delivery_price_snapshot', 'assembly_price_snapshot'),
                    'pickup_price_snapshot',
                    ('delivery_quote_confirmed', 'requires_online_payment', 'reservation_expires_at'),
                    ('subtotal_snapshot', 'total_snapshot', 'payment_status_display'),
                ),
            },
        ),
        (
            'Хронология',
            {
                'classes': ('tab',),
                'fields': (
                    ('confirmed_at', 'ready_at', 'transferred_to_delivery_at'),
                    ('completed_at', 'canceled_at'),
                ),
            },
        ),
        ('Для клиента', {'classes': ('tab',), 'fields': ('public_order_url_display', 'comment')}),
        (
            'Служебное',
            {
                'classes': ('tab',),
                'fields': (
                    ('id', 'created_at', 'updated_at'),
                    'carrier_order_uuid',
                    'carrier_request_started_at',
                ),
            },
        ),
    )

    def get_queryset(self, request):
        from django.db.models import OuterRef, Prefetch, Subquery

        from payment.models import OrderPayment

        latest_payment = OrderPayment.objects.filter(order=OuterRef('pk')).order_by('-created_at').values('status')[:1]
        queryset = (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                item_total=related_count(OrderItem, 'order_id'),
                payment_status=Subquery(latest_payment),
            )
            .prefetch_related(
                Prefetch(
                    'fulfillment_units',
                    queryset=FulfillmentUnit.objects.select_related(
                        'product',
                        'product__brand',
                        'order_item',
                        'network_pickup_point',
                        'store',
                        'warehouse',
                    ).order_by('order_item_id', 'unit_number'),
                )
            )
        )
        if user_has_pickup_order_scope(request.user):
            from pickup.permissions import filter_by_current_pickup_point

            return filter_by_current_pickup_point(request, queryset, 'network_pickup_point_id')

        if request.user.has_perm('order.view_order'):
            return queryset

        return queryset.none()

    def has_module_permission(self, request):
        return super().has_module_permission(request) or user_has_pickup_order_view(request.user)

    def has_view_permission(self, request, obj=None):
        if obj is not None and user_has_pickup_order_scope(request.user):
            from pickup.permissions import get_current_pickup_point

            pickup_point = get_current_pickup_point(request)
            return bool(
                pickup_point
                and obj.network_pickup_point_id == pickup_point.pk
                and user_has_pickup_order_view(request.user, obj)
            )
        return super().has_view_permission(request, obj) or user_has_pickup_order_view(request.user, obj)

    def has_change_permission(self, request, obj=None):
        if obj is not None and user_has_pickup_order_scope(request.user):
            return self.has_view_permission(request, obj) and super().has_change_permission(request, obj)
        return super().has_change_permission(request, obj)

    def _advance_order_status(self, request, obj: Order, target_status: str, action_label: str) -> bool:
        """Доводит заказ до целевого статуса через допустимые переходы"""

        from order.services import can_transition, change_order_status

        if obj.status == target_status:
            return True

        paths = {
            OrderStatusChoices.COMPLETED: (
                OrderStatusChoices.READY_FOR_PICKUP,
                OrderStatusChoices.COMPLETED,
            ),
            OrderStatusChoices.TRANSFERRED_TO_DELIVERY: (
                OrderStatusChoices.READY_TO_SHIP,
                OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
            ),
        }
        candidate_path = paths.get(target_status, (target_status,))

        for next_status in candidate_path:
            obj.refresh_from_db(fields=['status'])
            if obj.status == target_status:
                return True
            if obj.status == next_status:
                continue
            if can_transition(obj.status, target_status):
                change_order_status(obj, target_status, user=request.user, comment=action_label)
                return True
            if can_transition(obj.status, next_status):
                change_order_status(obj, next_status, user=request.user, comment=action_label)

        obj.refresh_from_db(fields=['status'])
        if obj.status == target_status:
            return True

        self.message_user(request, f'{action_label} невозможна из текущего статуса заказа.', level=messages.ERROR)
        return False

    def _finalize_order(self, request, obj: Order, action_label: str, required_status: str, target_status: str):
        """Общая логика финализации: валидация + сообщение + начисление"""
        from payment.models import PaymentStatusChoices
        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import issue_resolved_statuses

        payment = obj.latest_payment
        if not payment or payment.status != PaymentStatusChoices.PAID:
            self.message_user(request, f'{action_label} невозможна: заказ не оплачен', level=messages.ERROR)
            return False

        unit_statuses = set(obj.fulfillment_units.values_list('status', flat=True))
        blocked = unit_statuses - issue_resolved_statuses(
            is_transport_company=required_status == FulfillmentUnitStatusChoices.IN_DELIVERY
        )
        if blocked:
            labels = [dict(FulfillmentUnitStatusChoices.choices).get(s, s) for s in blocked]
            self.message_user(
                request,
                f'Не все единицы готовы. Обнаружены статусы: {", ".join(labels)}.',
                level=messages.ERROR,
            )
            return False

        return self._advance_order_status(request, obj, target_status, action_label)

    @action(description='Создать платёж', icon='payments', variant=ActionVariant.PRIMARY)
    def create_payment(self, request, obj: Order):
        """Создаёт черновой платёж (MANUAL / PREPAID) и открывает его карточку для редактирования.

        Unfold игнорирует return-значение submit-line actions — redirect обрабатывается
        через _payment_redirect_url в response_change (аналогично issue_order / ship_order).
        """
        from payment.models import OrderPayment

        if not request.user.is_superuser:
            self.message_user(request, 'Создание платежа доступно только суперпользователю', level=messages.ERROR)
            return

        existing = obj.payments.filter(is_active=True).order_by('-created_at').first()
        if existing:
            request._payment_redirect_url = reverse('admin:payment_orderpayment_change', args=(existing.pk,))
            return

        payment = OrderPayment(order=obj, amount=obj.total_snapshot or 0)
        payment.full_clean()
        payment.save()
        request._payment_redirect_url = reverse('admin:payment_orderpayment_change', args=(payment.pk,))

    def has_create_payment_permission(self, request, obj=None):
        if obj is None or not isinstance(obj, Order):
            return False
        if not request.user.is_superuser:
            return False
        if obj.status == OrderStatusChoices.CANCELED:
            return False
        # Показываем только если нет активного платежа
        return not obj.payments.filter(is_active=True).exists()

    @action(description='Заказ собран', icon='inventory_2', variant=ActionVariant.PRIMARY)
    def mark_ready_to_ship(self, request, obj: Order):
        if not self.has_mark_ready_to_ship_permission(request, obj):
            self.message_user(request, 'Заказ нельзя перевести в «Ожидает отправки».', level=messages.ERROR)
            return redirect(request.path)

        request._packing_redirect_url = reverse('admin:order_order_packing', args=(obj.pk,))
        return None

    @action(description='Выдать заказ', icon='check_circle', variant=ActionVariant.SUCCESS)
    def issue_order(self, request, obj: Order):
        request._issue_order_called = True
        from fulfillment.models import FulfillmentUnitStatusChoices

        if not self.has_issue_order_permission(request, obj):
            self.message_user(request, 'Выдача невозможна: заказ не оплачен или нет единиц', level=messages.ERROR)
            return redirect(request.path)

        if not self._finalize_order(
            request,
            obj,
            'Выдача',
            FulfillmentUnitStatusChoices.ISSUED,
            OrderStatusChoices.COMPLETED,
        ):
            return redirect(request.path)

        if obj.network_pickup_point_id:
            from pickup import services as pickup_services

            pickup_services.accrue_pickup_service_charges(
                order=obj, pickup_point=obj.network_pickup_point, created_by=request.user
            )

        self.message_user(request, f'Заказ выдан. Единиц: {obj.fulfillment_units.count()}', level=messages.SUCCESS)
        return None

    @action(description='Отгрузить заказ', icon='local_shipping', variant=ActionVariant.SUCCESS)
    def ship_order(self, request, obj: Order):
        request._ship_order_called = True
        from fulfillment.models import FulfillmentUnitStatusChoices

        if not self.has_ship_order_permission(request, obj):
            self.message_user(request, 'Отгрузка невозможна', level=messages.ERROR)
            return redirect(request.path)

        if not self._finalize_order(
            request,
            obj,
            'Отгрузка',
            FulfillmentUnitStatusChoices.IN_DELIVERY,
            OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        ):
            return redirect(request.path)

        # CDEK: создать накладную если ТК = CDEK и накладная ещё не создана
        if obj.transport_company_code == 'cdek' and not obj.tracking_number:
            try:
                from transport_companies.cdek.services import create_cdek_order
                from transport_companies.cdek.exceptions import CDEKError

                tracking_number = create_cdek_order(obj)
                self.message_user(
                    request,
                    f'Накладная CDEK создана: {tracking_number}',
                    level=messages.SUCCESS,
                )
            except CDEKError as exc:
                logger.exception('CDEKError при создании накладной для заказа #%s', obj.pk)
                self.message_user(
                    request,
                    f'Заказ отгружен, но накладная CDEK не создана: {exc}',
                    level=messages.WARNING,
                )
            except Exception:
                logger.exception('Ошибка при создании накладной CDEK для заказа #%s', obj.pk)
                self.message_user(
                    request,
                    'Заказ отгружен, но накладная CDEK не создана (внутренняя ошибка)',
                    level=messages.WARNING,
                )

        self.message_user(
            request, f'Заказ отгружен через ТК. Единиц: {obj.fulfillment_units.count()}', level=messages.SUCCESS
        )
        return None

    @action(description='Получен клиентом', icon='task_alt', variant=ActionVariant.SUCCESS)
    def complete_delivery(self, request, obj: Order):
        if not self.has_complete_delivery_permission(request, obj):
            self.message_user(request, 'Завершение доставки недоступно', level=messages.ERROR)
            return redirect(request.path)

        request._complete_delivery_redirect_url = reverse('admin:order_order_complete_delivery', args=(obj.pk,))
        return None

    def complete_delivery_view(self, request, order_id: int):
        """Запрашивает дату получения и завершает доставку"""

        from django.http import Http404
        from django.template.response import TemplateResponse

        from order.forms import CarrierDeliveryCompletionForm
        from order.services import complete_carrier_delivery

        obj = self.get_object(request, order_id)
        if obj is None:
            raise Http404

        order_url = reverse('admin:order_order_change', args=(obj.pk,))
        if not self.has_complete_delivery_permission(request, obj):
            self.message_user(request, 'Завершение доставки недоступно', level=messages.ERROR)
            return redirect(order_url)

        form = CarrierDeliveryCompletionForm(request.POST or None)
        if request.method != 'POST' or not form.is_valid():
            context = {
                **self.admin_site.each_context(request),
                'title': f'Получение заказа #{obj.number}',
                'order': obj,
                'order_url': order_url,
                'form': form,
            }
            return TemplateResponse(request, 'admin/order/complete_delivery.html', context)

        try:
            complete_carrier_delivery(obj, user=request.user, completed_at=form.cleaned_data['completed_at'])
        except Exception as exc:
            logger.exception('Carrier delivery completion failed for order #%s', obj.pk)
            self.message_user(request, f'Не удалось завершить доставку: {exc}', level=messages.ERROR)
            return redirect(order_url)

        self.message_user(request, 'Заказ получен клиентом и завершён', level=messages.SUCCESS)
        return redirect(order_url)

    @action(description='Невыкуп ТК', icon='assignment_return', variant=ActionVariant.WARNING)
    def transport_no_show(self, request, obj: Order):
        request._transport_no_show_called = True

        if not self.has_transport_no_show_permission(request, obj):
            self.message_user(
                request, 'Невыкуп ТК можно оформить только для отгруженного заказа.', level=messages.ERROR
            )
            return redirect(request.path)

        from django.db import transaction as db_tx

        from order.services import cancel_order as cancel_order_service
        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        try:
            with db_tx.atomic():
                units = list(
                    obj.fulfillment_units.select_for_update(of=('self',))
                    .select_related('order', 'order_item')
                    .filter(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
                )
                for unit in units:
                    set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER,
                        user=request.user,
                        comment='Клиент не забрал отправление у перевозчика',
                    )
                cancel_order_service(obj, user=request.user, reason='Невыкуп через транспортную компанию')
        except Exception as exc:
            logger.exception('Transport no-show failed for order #%s', obj.pk)
            self.message_user(request, f'Не удалось оформить невыкуп ТК: {exc}', level=messages.ERROR)
            return redirect(request.path)

        self.message_user(
            request,
            f'Невыкуп ТК оформлен. Единиц возвращается от ТК: {len(units)}',
            level=messages.SUCCESS,
        )
        return None

    @action(description='Отменить заказ', icon='cancel', variant=ActionVariant.DANGER)
    def cancel_order(self, request, obj: Order):
        """Отменяет заказ и освобождает резервы. Доступно только суперпользователю"""

        request._cancel_order_called = True

        if not request.user.is_superuser:
            self.message_user(request, 'Отмена заказа доступна только суперпользователю', level=messages.ERROR)
            return redirect(request.path)

        if obj.status in {OrderStatusChoices.CANCELED, OrderStatusChoices.COMPLETED}:
            self.message_user(
                request,
                f'Заказ в статусе «{obj.get_status_display()}» отменить нельзя',
                level=messages.ERROR,
            )
            return redirect(request.path)

        from order.services import cancel_order as cancel_order_service

        try:
            cancel_order_service(obj, user=request.user, reason='Отменён суперпользователем в админке')
        except Exception as exc:
            logger.exception('Cancel order failed for #%s', obj.pk)
            self.message_user(request, f'Не удалось отменить заказ: {exc}', level=messages.ERROR)
            return redirect(request.path)

        self.message_user(request, f'Заказ #{obj.number} отменён, резервы освобождены', level=messages.SUCCESS)
        return None

    def has_cancel_order_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        return bool(
            request.user.is_superuser
            and obj is not None
            and obj.status not in {OrderStatusChoices.CANCELED, OrderStatusChoices.COMPLETED}
        )

    def _resolve_order(self, request, obj):
        if obj is None:
            return None
        if isinstance(obj, Order):
            return obj
        return self.get_object(request, obj)

    def _can_finalize(self, order, *, require_tc: bool = False) -> bool:
        if order.status in {OrderStatusChoices.CANCELED, OrderStatusChoices.COMPLETED}:
            return False
        if require_tc and order.status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY:
            return False
        if require_tc and order.delivery_method not in CARRIER_DELIVERY_METHODS:
            return False
        if require_tc and order.status != OrderStatusChoices.READY_TO_SHIP:
            return False
        from payment.models import PaymentStatusChoices

        payment = order.latest_payment
        return payment and payment.status == PaymentStatusChoices.PAID and order.fulfillment_units.exists()

    def has_issue_order_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        return obj is not None and self._can_finalize(obj)

    @action(
        description='Перейти к выдаче',
        url_path='open-issue-page',
        icon='check_circle',
        variant=ActionVariant.PRIMARY,
        permissions=['issue_page'],
    )
    def open_issue_page(self, request, object_id: str):
        return redirect(reverse('admin:order_order_issue', args=(object_id,)))

    def has_issue_page_permission(self, request, object_id: str) -> bool:
        obj = self.get_object(request, object_id)
        if not (obj and obj.network_pickup_point_id and self._has_issue_view_permission(request, obj)):
            return False
        # ТК/курьер — после приёмки товаров и до отгрузки (собирается / готов к отправке);
        # самовывоз с сетевого ПВЗ — когда заказ готов к выдаче.
        if obj.delivery_method in CARRIER_DELIVERY_METHODS:
            return obj.status in {OrderStatusChoices.AWAITING_ASSEMBLY, OrderStatusChoices.READY_TO_SHIP}
        return obj.status == OrderStatusChoices.READY_FOR_PICKUP

    def has_ship_order_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        return obj is not None and self._can_finalize(obj, require_tc=True)

    def has_mark_ready_to_ship_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        if obj is None or obj.delivery_method not in CARRIER_DELIVERY_METHODS:
            return False
        if obj.status != OrderStatusChoices.AWAITING_ASSEMBLY:
            return False

        from fulfillment.models import FulfillmentUnitStatusChoices

        units = obj.fulfillment_units.all()
        return (
            units.filter(status=FulfillmentUnitStatusChoices.DELIVERED).exists()
            and not units.filter(
                status__in=(FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT)
            ).exists()
        )

    def has_transport_no_show_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        return bool(
            request.user.is_superuser
            and obj is not None
            and obj.delivery_method in CARRIER_DELIVERY_METHODS
            and obj.status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY
            and obj.fulfillment_units.filter(status=FulfillmentUnitStatusChoices.IN_DELIVERY).exists()
        )

    def has_complete_delivery_permission(self, request, obj=None):
        obj = self._resolve_order(request, obj)
        if not (
            request.user.is_superuser
            and obj is not None
            and obj.delivery_method in CARRIER_DELIVERY_METHODS
            and obj.status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY
        ):
            return False
        units = obj.fulfillment_units.all()
        return units.exists() and not units.exclude(status=FulfillmentUnitStatusChoices.IN_DELIVERY).exists()

    def get_actions_submit_line(self, request, object_id):
        actions = super().get_actions_submit_line(request, object_id)
        obj = self.get_object(request, object_id)
        if obj is None:
            return actions

        is_tk = obj.delivery_method in CARRIER_DELIVERY_METHODS
        app = self.model._meta.app_label
        model = self.model._meta.model_name
        create_payment_name = f'{app}_{model}_create_payment'
        mark_ready_to_ship_name = f'{app}_{model}_mark_ready_to_ship'
        issue_name = f'{app}_{model}_issue_order'
        ship_name = f'{app}_{model}_ship_order'
        complete_delivery_name = f'{app}_{model}_complete_delivery'
        transport_no_show_name = f'{app}_{model}_transport_no_show'
        cancel_name = f'{app}_{model}_cancel_order'

        if not self.has_create_payment_permission(request, obj):
            actions = [a for a in actions if a.action_name != create_payment_name]

        if not self.has_cancel_order_permission(request, obj):
            actions = [a for a in actions if a.action_name != cancel_name]

        if not self.has_mark_ready_to_ship_permission(request, obj):
            actions = [a for a in actions if a.action_name != mark_ready_to_ship_name]

        if not self.has_transport_no_show_permission(request, obj):
            actions = [a for a in actions if a.action_name != transport_no_show_name]

        if not self.has_complete_delivery_permission(request, obj):
            actions = [a for a in actions if a.action_name != complete_delivery_name]

        if is_tk:
            actions = [a for a in actions if a.action_name != issue_name]
            if not self._can_finalize(obj, require_tc=True):
                actions = [a for a in actions if a.action_name != ship_name]
        else:
            actions = [a for a in actions if a.action_name != ship_name]
            if not self._can_finalize(obj):
                actions = [a for a in actions if a.action_name != issue_name]

        return actions

    def response_change(self, request, obj):
        """Перехватывает redirect-ы от submit-line actions, которые Unfold не возвращает напрямую."""
        if packing_url := getattr(request, '_packing_redirect_url', None):
            return redirect(packing_url)
        if complete_delivery_url := getattr(request, '_complete_delivery_redirect_url', None):
            return redirect(complete_delivery_url)
        if (
            getattr(request, '_issue_order_called', False)
            or getattr(request, '_ship_order_called', False)
            or getattr(request, '_transport_no_show_called', False)
            or getattr(request, '_cancel_order_called', False)
        ):
            return redirect(reverse('admin:order_order_change', args=(obj.pk,)))
        if payment_url := getattr(request, '_payment_redirect_url', None):
            return redirect(payment_url)
        return super().response_change(request, obj)

    @display(description='Статус', ordering='status', label=ORDER_STATUS_LABELS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Доставка', ordering='delivery_method', label=DELIVERY_METHOD_LABELS)
    def delivery_method_badge(self, obj):
        return obj.delivery_method, obj.get_delivery_method_display()

    @admin.display(description='ТК', ordering='transport_company_code')
    def transport_company_badge(self, obj):
        if obj.delivery_method not in CARRIER_DELIVERY_METHODS or not obj.transport_company_code:
            return '—'
        return obj.get_transport_company_code_display()

    @display(description='Позиций', ordering='item_total')
    def item_count(self, obj):
        return obj.item_total

    @display(description='Итого', ordering='total_snapshot')
    def total_snapshot_display(self, obj):
        return format_money(obj.total_snapshot)

    @display(description='Оплата', ordering='payment_status', label=PAYMENT_STATUS_LABELS)
    def payment_status_badge(self, obj):
        ps = getattr(obj, 'payment_status', None)
        if not ps:
            return None
        from payment.models import PaymentStatusChoices

        return ps, dict(PaymentStatusChoices.choices).get(ps, ps)

    @admin.display(description='Статус оплаты')
    def payment_status_display(self, obj):
        payment = obj.latest_payment
        if not payment:
            return 'Нет платежа'
        payment_url = reverse('admin:payment_orderpayment_change', args=(payment.pk,))
        return format_html(
            '<a href="{}">{}</a> ({} из {})',
            payment_url,
            payment.get_status_display(),
            format_money(payment.paid_amount),
            format_money(payment.amount),
        )

    @admin.display(description='Ссылка для клиента')
    def public_order_url_display(self, obj):
        if not obj or not obj.number:
            return '—'
        path = reverse('public_order_page', args=(obj.number,))
        url = f'https://{settings.DOMAIN}{path}'
        return format_html('<a href="{url}" target="_blank" rel="noopener">{url}</a>', url=url)

    def save_model(self, request, obj, form, change):
        """Смена статуса в админке проходит через статус-машину (order.services)"""

        if not (change and 'status' in form.changed_data):
            super().save_model(request, obj, form, change)
            return

        from order.services import can_transition, change_order_status

        old_status = Order.objects.only('status').get(pk=obj.pk).status
        new_status = obj.status

        if new_status == OrderStatusChoices.COMPLETED:
            obj.status = old_status
            super().save_model(request, obj, form, change)
            self.message_user(
                request,
                'Статус «Завершен» устанавливается только через завершение выдачи или доставки.',
                level=messages.ERROR,
            )
            return

        if old_status == new_status:
            super().save_model(request, obj, form, change)
            return

        if not can_transition(old_status, new_status):
            obj.status = old_status
            super().save_model(request, obj, form, change)
            self.message_user(
                request,
                f'Переход «{dict(OrderStatusChoices.choices).get(old_status, old_status)}» → '
                f'«{dict(OrderStatusChoices.choices).get(new_status, new_status)}» недопустим. Статус не изменён.',
                level=messages.ERROR,
            )
            return

        # Сохраняем остальные поля со старым статусом, затем проводим переход с side-effects
        obj.status = old_status
        super().save_model(request, obj, form, change)
        change_order_status(obj, new_status, user=request.user)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)

        from order.services import sync_order_after_items_change
        from catalog.services import InsufficientStockError

        order = form.instance
        try:
            sync_order_after_items_change(order)
        except InsufficientStockError as error:
            # Не блокируем сохранение в админке: позиции сохранены, но резерв не удержан
            sync_order_after_items_change(order, reserve_new=False)
            self.message_user(
                request,
                f'Позиции сохранены, но остаток не зарезервирован: {"; ".join(error.messages)}',
                level=messages.WARNING,
            )

        if not change and order.network_pickup_point_id:
            from django.db import transaction

            from order.notifications import notify_pvz_managers_new_order

            order_id = order.pk
            transaction.on_commit(lambda: notify_pvz_managers_new_order(order_id))

    def save_formset(self, request, form, formset, change):
        if hasattr(formset, 'model') and formset.model is OrderDocument:
            instances = formset.save(commit=False)
            for obj in formset.deleted_objects:
                obj.delete()
            for instance in instances:
                if not instance.uploaded_by_id:
                    instance.uploaded_by = request.user
                instance.save()
            formset.save_m2m()
            return

        super().save_formset(request, form, formset, change)
        if not hasattr(formset, 'model') or formset.model is not FulfillmentUnit:
            return

        from django.core.exceptions import ValidationError

        from fulfillment.models import FulfillmentUnitStatusChoices
        from fulfillment.services import set_unit_status

        order = form.instance
        processed = 0
        for unit_form in formset.forms:
            if not unit_form.has_changed() or 'status' not in unit_form.changed_data:
                continue
            unit = unit_form.instance
            new_status = unit.status
            comment = unit_form.cleaned_data.get('comment', '')
            if new_status in {
                FulfillmentUnitStatusChoices.ISSUED,
                FulfillmentUnitStatusChoices.RETURN_PENDING,
                FulfillmentUnitStatusChoices.RETURN_REQUESTED,
                FulfillmentUnitStatusChoices.RETURNED,
                FulfillmentUnitStatusChoices.RETURN_REJECTED,
                FulfillmentUnitStatusChoices.CANCELED,
                FulfillmentUnitStatusChoices.LOST,
            }:
                try:
                    set_unit_status(unit=unit, status=new_status, user=request.user, comment=comment or '')
                except ValidationError as exc:
                    self.message_user(request, '; '.join(exc.messages), level=messages.ERROR)
                    continue
                processed += 1

        if processed:
            if any(u.status == FulfillmentUnitStatusChoices.ISSUED for u in order.fulfillment_units.all()):
                from pickup import services as pickup_services

                network_point = order.network_pickup_point
                if network_point:
                    pickup_services.accrue_pickup_service_charges(
                        order=order, pickup_point=network_point, created_by=request.user
                    )
            self.message_user(request, f'Обработано единиц: {processed}', level=messages.SUCCESS)


@admin.register(OrderItem)
class OrderItemAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'order',
        'seller',
        'product',
        'warehouse',
        'quantity',
        'retail_price_display',
        'discount_display',
        'wholesale_price_display',
        'total_display',
        'status_badge',
        'created_at',
    )
    list_display_links = ('id',)

    list_filter = (
        ('order', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('status', ChoicesDropdownFilter),
        ('retail_price_snapshot', RangeNumericFilter),
        ('created_at', RangeDateTimeFilter),
        'is_active',
    )
    list_select_related = (
        'order',
        'order__city',
        'order__customer',
        'seller',
        'product',
        'product__brand',
        'warehouse',
    )
    autocomplete_fields = ('order', 'seller', 'product', 'warehouse')
    autocomplete_depends_on = {
        'product': 'seller',
        'warehouse': ('seller', 'seller_branch__seller'),
    }

    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'order__number',
        'seller__name',
        'product__name',
        'product__sku',
        'product__oem',
        'product__oem_codes__element_icontains',
        'reject_reason',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True
    list_horizontal_scrollbar_top = True
    list_per_page = 50

    fieldsets = (
        (
            'Позиция',
            {
                'fields': (
                    'order',
                    ('seller', 'warehouse'),
                    'product',
                    ('quantity', 'status'),
                    ('retail_price_snapshot', 'discount_snapshot', 'wholesale_price_snapshot'),
                    'reject_reason',
                    'is_active',
                )
            },
        ),
        (
            'Служебное',
            {'fields': (('id', 'created_at', 'updated_at'),)},
        ),
    )

    @display(description='Розница', ordering='retail_price_snapshot')
    def retail_price_display(self, obj):
        return format_money(obj.retail_price_snapshot)

    @display(description='Скидка/ед.', ordering='discount_snapshot')
    def discount_display(self, obj):
        return format_money(obj.discount_snapshot)

    @display(description='Опт', ordering='wholesale_price_snapshot')
    def wholesale_price_display(self, obj):
        return format_money(obj.wholesale_price_snapshot)

    @display(description='Сумма')
    def total_display(self, obj):
        return format_money(obj.line_total)

    @display(description='Статус', ordering='status', label=ORDER_ITEM_STATUS_LABELS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()
