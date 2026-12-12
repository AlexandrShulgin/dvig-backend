from urllib.parse import urlencode

from django import forms
from django.db import transaction
from django.http import HttpResponseRedirect
from django.urls import path, reverse
from django.utils import timezone
from django.contrib import admin, messages
from django.db.models import Q, Count, Prefetch
from django.utils.html import format_html
from django.core.exceptions import ValidationError, PermissionDenied
from django.template.response import TemplateResponse

from catalog.oem import oem_partial_filter
from fulfillment import services
from common.admin import BaseModelAdmin, SYSTEM_FIELDSET
from order.models import OrderStatusChoices, DeliveryTypeChoices
from catalog.models import Picture
from fulfillment.models import (
    SupplierReturn,
    FulfillmentUnit,
    FulfillmentEvent,
    FulfillmentAttachment,
    SupplierReturnStatusChoices,
    FulfillmentUnitStatusChoices,
    FulfillmentAttachmentTypeChoices,
)

from unfold.enums import ActionVariant
from unfold.decorators import action
from unfold.contrib.filters.admin import RangeDateTimeFilter, ChoicesDropdownFilter, AutocompleteSelectMultipleFilter


# Единый источник цвета статуса единицы — fulfillment/services.py (STATUS_VARIANTS)
FULFILLMENT_STATUS_LABELS = services.STATUS_VARIANTS

MSG_ORDER_NOT_FOUND = 'Заказ не найден. Проверьте номер заказа, телефон или ФИО клиента и повторите поиск.'
MSG_ORDER_OTHER_PICKUP = 'Заказ находится в другом ПВЗ. Направьте клиента по адресу: {address}.'
MSG_ORDER_MULTIPLE = (
    'Найдено несколько заказов. Уточните номер заказа или телефон клиента, чтобы открыть один список единиц.'
)
FULFILLMENT_UNIT_ADMIN_STATUSES = frozenset(
    {
        FulfillmentUnitStatusChoices.DELIVERED,
        FulfillmentUnitStatusChoices.DAMAGED,
    }
)


def _admin_index_url(query: dict | None = None) -> str:
    url = reverse('admin:index')
    if not query:
        return url

    return f'{url}?{urlencode(query, doseq=True)}'


def _unit_changelist_url(query: dict | None = None) -> str:
    url = reverse('admin:fulfillment_fulfillmentunit_changelist')
    if not query:
        return url

    return f'{url}?{urlencode(query, doseq=True)}'


def _order_change_url(order_pk: int) -> str:
    return reverse('admin:order_order_change', args=(order_pk,))


def _order_issue_url(order_pk: int) -> str:
    return reverse('admin:order_order_issue', args=(order_pk,))


def _has_fulfillment_workplace_access(user) -> bool:
    return bool(
        getattr(user, 'is_active', False)
        and (
            user.is_superuser
            or user.has_perm('fulfillment.view_fulfillmentunit')
            or services.get_accessible_network_pickup_points(user).exists()
        )
    )


def _has_pickup_unit_scope(user) -> bool:
    return bool(
        getattr(user, 'is_active', False)
        and not user.is_superuser
        and services.get_accessible_network_pickup_points(user).exists()
    )


def _filter_by_pickup_unit_scope(request, queryset, field_name: str):
    if not _has_pickup_unit_scope(request.user):
        return queryset

    from pickup.permissions import filter_by_current_pickup_point

    return filter_by_current_pickup_point(request, queryset, field_name)


class FulfillmentQueueFilter(admin.SimpleListFilter):
    title = 'Очередь'
    parameter_name = 'queue'

    def lookups(self, request, model_admin):
        return (
            ('in_transit', 'В пути'),
            ('ready', 'Готовы к выдаче'),
            ('in_delivery', 'Переданы в доставку'),
            ('returning_from_carrier', 'Возвращаются от ТК'),
            ('problem', 'Проблемные'),
            ('return_requested', 'Запрошен возврат'),
            ('return_in_transit', 'Клиент отправил возврат'),
            ('return_waived', 'Товар оставлен клиенту'),
            ('return_pending', 'Ожидают возврата'),
            ('issued_today', 'Выдано сегодня'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'in_transit':
            return queryset.filter(
                status__in=[FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT]
            )
        if self.value() == 'ready':
            return queryset.filter(status=FulfillmentUnitStatusChoices.DELIVERED)
        if self.value() == 'in_delivery':
            return queryset.filter(status=FulfillmentUnitStatusChoices.IN_DELIVERY)
        if self.value() == 'returning_from_carrier':
            return queryset.filter(status=FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER)
        if self.value() == 'problem':
            return queryset.filter(
                status__in=[
                    FulfillmentUnitStatusChoices.DAMAGED,
                    FulfillmentUnitStatusChoices.RETURN_REJECTED,
                    FulfillmentUnitStatusChoices.CANCELED,
                    FulfillmentUnitStatusChoices.LOST,
                ]
            )
        if self.value() == 'return_requested':
            return queryset.filter(status=FulfillmentUnitStatusChoices.RETURN_REQUESTED)
        if self.value() in {'return_in_transit', 'return_waived'}:
            return queryset.filter(status=self.value())
        if self.value() == 'return_pending':
            return queryset.filter(status=FulfillmentUnitStatusChoices.RETURN_PENDING)
        if self.value() == 'issued_today':
            return queryset.filter(status=FulfillmentUnitStatusChoices.ISSUED, issued_at__date=timezone.localdate())

        return queryset


@admin.register(FulfillmentUnit)
class FulfillmentUnitAdmin(BaseModelAdmin):
    actions_submit_line = ['accept_carrier_return', 'restore_refused_at_receipt', 'refund_customer_return']
    list_display = (
        'unit_list_link',
        'order_list_link',
        'status',
        'product',
        'supplier_display',
        'customer_refund_status',
    )
    list_display_links = ('unit_list_link',)
    list_filter = (
        FulfillmentQueueFilter,
        ('order', AutocompleteSelectMultipleFilter),
        ('status', ChoicesDropdownFilter),
        ('delivery_method', ChoicesDropdownFilter),
        ('network_pickup_point', AutocompleteSelectMultipleFilter),
        ('store', AutocompleteSelectMultipleFilter),
        ('received_at', RangeDateTimeFilter),
        ('issued_at', RangeDateTimeFilter),
    )
    list_select_related = (
        'order',
        'order__customer',
        'order__city',
        'order_item',
        'seller',
        'product',
        'product__brand',
        'warehouse',
        'network_pickup_point',
        'store',
        'received_by',
        'issued_by',
        'refused_by',
        'return_received_by',
        'return_rejected_by',
        'customer_refunded_by',
        'customer_refund_payment',
        'returned_by',
    )
    autocomplete_fields = (
        'order',
        'order_item',
        'seller',
        'product',
        'warehouse',
        'network_pickup_point',
        'store',
        'received_by',
        'issued_by',
        'refused_by',
        'return_received_by',
        'return_rejected_by',
        'customer_refunded_by',
        'customer_refund_payment',
        'returned_by',
    )
    autocomplete_depends_on = {
        'order_item': 'order',
        'product': 'seller',
    }
    search_fields = (
        'id',
        'order__number',
        'order__customer__username',
        'order__customer__first_name',
        'order__customer__last_name',
        'order__customer__phone',
        'product__name',
        'product__sku',
        'network_pickup_point__name',
        'network_pickup_point__address',
    )
    readonly_fields = (
        'id',
        'unit_number',
        'status',
        'retail_amount',
        'profit_amount',
        'destination_display',
        'received_by',
        'issued_by',
        'refused_by',
        'return_received_by',
        'return_rejected_by',
        'customer_refunded_by',
        'customer_refund_payment',
        'returned_by',
        'received_at',
        'issued_at',
        'refused_at',
        'return_received_at',
        'return_tracking_number',
        'return_shipped_at',
        'return_rejected_at',
        'customer_refunded_at',
        'customer_refunded_amount',
        'returned_at',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        ('Единица', {'fields': ('order', 'order_item', 'product', 'status')}),
        (
            'Доставка',
            {'fields': ('destination_display',)},
        ),
        ('Деньги', {'fields': (('retail_amount', 'profit_amount'),)}),
        (
            'Автоматически заполнено',
            {
                'fields': (
                    ('received_by', 'received_at'),
                    ('issued_by', 'issued_at'),
                    ('refused_by', 'refused_at'),
                    ('return_received_by', 'return_received_at'),
                    ('return_rejected_by', 'return_rejected_at'),
                    ('customer_refunded_by', 'customer_refunded_at'),
                    ('customer_refund_payment', 'customer_refunded_amount'),
                    ('return_tracking_number', 'return_shipped_at'),
                    ('returned_by', 'returned_at'),
                )
            },
        ),
        ('Причины', {'fields': ('problem_reason', 'customer_refusal_reason', 'return_rejection_reason', 'comment')}),
        SYSTEM_FIELDSET,
    )
    date_hierarchy = 'created_at'
    actions = ()

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None:
            return fields if obj is None else (*fields, 'order', 'order_item', 'product')
        return *fields, 'order', 'order_item', 'product'

    def get_actions_submit_line(self, request, object_id=None):
        """Показывает submit-line кнопки только для подходящего статуса единицы.

        Unfold по умолчанию показывает action из actions_submit_line всегда, если у
        @action не задан permissions=[...]. Но указывать permissions нельзя: тогда
        Unfold проверяет право и в момент сохранения, передавая object_id=None, и
        действие падает с PermissionDenied. Поэтому фильтруем видимость здесь — по
        фактическому объекту, используя те же has_<action>_permission.
        """
        actions = super().get_actions_submit_line(request, object_id)
        obj = self.get_object(request, object_id) if object_id else None
        visibility_checks = {
            'accept_carrier_return': self.has_accept_carrier_return_permission,
            'restore_refused_at_receipt': self.has_restore_refused_at_receipt_permission,
            'refund_customer_return': self.has_refund_customer_return_permission,
        }

        visible_actions = []
        for unfold_action in actions:
            check = visibility_checks.get(unfold_action.method.__name__)
            if check is None or check(request, obj):
                visible_actions.append(unfold_action)
        return visible_actions

    @action(description='Вернуть деньги клиенту', icon='currency_exchange', variant=ActionVariant.PRIMARY)
    def refund_customer_return(self, request, obj: FulfillmentUnit):
        if not self.has_refund_customer_return_permission(request, obj):
            raise PermissionDenied
        url = reverse('admin:order_order_customer_return', args=(obj.order_id,))
        return HttpResponseRedirect(f'{url}?unit={obj.pk}')

    def has_refund_customer_return_permission(self, request, obj=None):
        from fulfillment.returns import CUSTOMER_RETURN_STATUSES

        return bool(
            obj
            and request.user.is_superuser
            and obj.status in CUSTOMER_RETURN_STATUSES
            and obj.customer_refunded_amount < obj.retail_amount
        )

    @action(description='Исправить: товар остался в ПВЗ', icon='undo', variant=ActionVariant.WARNING)
    def restore_refused_at_receipt(self, request, obj: FulfillmentUnit):
        if not self.has_restore_refused_at_receipt_permission(request, obj):
            self.message_user(request, 'Исправление недоступно', level=messages.ERROR)
            return HttpResponseRedirect(request.path)

        services.set_unit_status(
            unit=obj,
            status=FulfillmentUnitStatusChoices.RETURN_PENDING,
            user=request.user,
            comment='Исправление ошибочного отказа при доставке: товар остался в ПВЗ',
        )
        self.message_user(request, 'Единица ожидает возврата поставщику', level=messages.SUCCESS)
        return HttpResponseRedirect(request.path)

    @staticmethod
    def has_restore_refused_at_receipt_permission(request, obj=None):
        return bool(
            obj
            and request.user.is_superuser
            and obj.status == FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT
            and obj.order.status == OrderStatusChoices.CANCELED
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                'receive/',
                self.admin_site.admin_view(self.receive_view),
                name='fulfillment_fulfillmentunit_receive',
            ),
            path(
                'customer-returns/',
                self.admin_site.admin_view(self.customer_returns_view),
                name='fulfillment_fulfillmentunit_customer_returns',
            ),
            path(
                'supplier-returns/',
                self.admin_site.admin_view(self.supplier_returns_view),
                name='fulfillment_fulfillmentunit_supplier_returns',
            ),
            path(
                'workplace-search/',
                self.admin_site.admin_view(self.workplace_search_view),
                name='fulfillment_fulfillmentunit_workplace_search',
            ),
        ]
        return custom_urls + urls

    def has_module_permission(self, request):
        return super().has_module_permission(request) or _has_fulfillment_workplace_access(request.user)

    def has_view_permission(self, request, obj=None):
        if obj is not None and _has_pickup_unit_scope(request.user):
            from pickup.permissions import get_current_pickup_point

            pickup_point = get_current_pickup_point(request)
            return bool(
                pickup_point
                and obj.network_pickup_point_id == pickup_point.pk
                and services.can_access_unit(request.user, obj, services.PickupPointPermission.ORDERS_VIEW)
            )
        if super().has_view_permission(request, obj):
            return True
        if obj is None:
            return _has_fulfillment_workplace_access(request.user)
        return services.can_access_unit(request.user, obj, services.PickupPointPermission.ORDERS_VIEW)

    def has_change_permission(self, request, obj=None):
        if obj is not None and _has_pickup_unit_scope(request.user):
            return self.has_view_permission(request, obj) and services.can_access_unit(
                request.user, obj, services.PickupPointPermission.ORDERS_RECEIVE
            )
        if super().has_change_permission(request, obj):
            return True
        if obj is None:
            return _has_fulfillment_workplace_access(request.user)
        return services.can_access_unit(request.user, obj, services.PickupPointPermission.ORDERS_RECEIVE)

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(*self.list_select_related)
        queryset = _filter_by_pickup_unit_scope(request, queryset, 'network_pickup_point_id')

        if _has_pickup_unit_scope(request.user) or request.user.has_perm('fulfillment.view_fulfillmentunit'):
            return queryset

        return queryset.none()

    def get_search_results(self, request, queryset, search_term):
        queryset, use_distinct = super().get_search_results(request, queryset, search_term)
        if (
            request.GET.get('app_label') == 'fulfillment'
            and request.GET.get('model_name') == 'supplierreturn'
            and request.GET.get('field_name') == 'units'
        ):
            queryset = queryset.filter(status=FulfillmentUnitStatusChoices.RETURN_PENDING).exclude(
                supplier_returns__status=SupplierReturnStatusChoices.DRAFT
            )
        return queryset, use_distinct

    def workplace_search_view(self, request):
        query = request.GET.get('q', '').strip()
        base_query = {'q': query}

        if not query:
            return HttpResponseRedirect(_admin_index_url())

        from pickup.permissions import get_current_pickup_point

        pickup_point = get_current_pickup_point(request)
        result = services.search_network_pickup_orders(request.user, query)
        own_orders = [
            order for order in result.own_orders if pickup_point and order.network_pickup_point_id == pickup_point.pk
        ]

        if len(own_orders) == 1:
            return HttpResponseRedirect(_order_issue_url(own_orders[0].pk))
        if len(own_orders) > 1:
            messages.info(request, MSG_ORDER_MULTIPLE)
            return HttpResponseRedirect(_admin_index_url(base_query))

        if result.other_point_orders:
            other_order = result.other_point_orders[0]
            other_point = other_order.network_pickup_point
            other_address = other_point.address if other_point else 'адрес не указан'
            messages.warning(request, MSG_ORDER_OTHER_PICKUP.format(address=other_address))
            return HttpResponseRedirect(_admin_index_url(base_query))

        messages.error(request, MSG_ORDER_NOT_FOUND)
        return HttpResponseRedirect(_admin_index_url(base_query))

    def _workplace_redirect(self, request) -> HttpResponseRedirect:
        query = request.GET.urlencode()
        url = request.path
        if query:
            url = f'{url}?{query}'
        return HttpResponseRedirect(url)

    def _get_workplace_queryset(
        self,
        request,
        statuses: set[str] | frozenset[str],
        delivery_methods: set[str] | frozenset[str] | None = None,
    ):
        # Рабочие места ПВЗ оперируют физически принятыми единицами независимо от способа
        # доставки заказа (самовывоз, ТК, курьер) — иначе единицы из ТК/курьерских заказов
        # (отменённые, невыкуп ТК) не попадают на приём возвратов и возврат поставщику,
        # хотя считаются в счётчиках дашборда.
        delivery_methods = delivery_methods or {
            DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            DeliveryTypeChoices.TRANSPORT_COMPANY,
            DeliveryTypeChoices.CITY_COURIER,
        }
        queryset = (
            FulfillmentUnit.objects.filter(
                delivery_method__in=delivery_methods,
                status__in=statuses,
                network_pickup_point_id__isnull=False,
            )
            .select_related(
                'order',
                'order__customer',
                'order_item',
                'product',
                'product__brand',
                'warehouse',
                'network_pickup_point',
            )
            .prefetch_related(Prefetch('product__pictures', queryset=Picture.objects.order_by('sort_order')))
            .order_by('order__number', 'order_item_id', 'unit_number')
        )

        queryset = _filter_by_pickup_unit_scope(request, queryset, 'network_pickup_point_id')

        query = request.GET.get('q', '').strip()
        if query:
            queryset = queryset.filter(
                Q(order__number__icontains=query)
                | Q(order__customer__phone__icontains=query)
                | Q(order__customer__first_name__icontains=query)
                | Q(order__customer__last_name__icontains=query)
                | Q(product__name__icontains=query)
                | Q(product__sku__icontains=query)
                | oem_partial_filter(query, prefix='product__')
                | Q(warehouse__name__icontains=query)
            )

        return queryset

    def _get_workplace_pickup_points(self, request):
        """Возвращает ПВЗ, выбранный для текущего рабочего места"""

        from pickup.models import PickupPoint
        from pickup.permissions import get_current_pickup_point

        if _has_pickup_unit_scope(request.user):
            pickup_point = get_current_pickup_point(request)
            return PickupPoint.objects.filter(pk=pickup_point.pk) if pickup_point else PickupPoint.objects.none()
        if request.user.is_superuser or request.user.has_perm('fulfillment.view_fulfillmentunit'):
            return PickupPoint.objects.order_by('name', 'address')
        return PickupPoint.objects.none()

    def _get_workplace_unit(
        self,
        request,
        unit_id: str,
        statuses: set[str] | frozenset[str],
        delivery_methods: set[str] | frozenset[str] | None = None,
    ) -> FulfillmentUnit:
        if not unit_id.isdigit():
            raise FulfillmentUnit.DoesNotExist
        return (
            self._get_workplace_queryset(request, statuses, delivery_methods)
            .select_for_update(of=('self',))
            .get(pk=int(unit_id))
        )

    def _save_uploaded_photos(
        self,
        request,
        unit: FulfillmentUnit,
        attachment_type: str,
        comment: str = '',
    ) -> int:
        photos = request.FILES.getlist('photos')
        count = 0
        for photo in photos:
            FulfillmentAttachment.objects.create(
                unit=unit,
                attachment_type=attachment_type,
                image=photo,
                uploaded_by=request.user,
                comment=comment,
            )
            count += 1
        return count

    def _render_workplace(
        self, request, *, title: str, mode: str, units, empty_message: str, groups=None, supplier_returns=None
    ):
        context = {
            **self.admin_site.each_context(request),
            'title': title,
            'mode': mode,
            'units': units,
            'groups': groups,
            'supplier_returns': supplier_returns,
            'empty_message': empty_message,
            'q': request.GET.get('q', '').strip(),
            'opts': self.model._meta,
        }
        return TemplateResponse(request, 'admin/fulfillment/fulfillmentunit/workplace.html', context)

    @staticmethod
    def _delivery_meta(order) -> dict:
        """Бейдж назначения заказа на приёмке: выдача клиенту / отправка ТК / курьер."""
        if order.status == OrderStatusChoices.CANCELED:
            return {
                'label': 'Заказ отменён — можно отказаться при курьере',
                'icon': 'assignment_return',
                'variant': 'danger',
            }
        if order.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY:
            return {'label': 'Отправка ТК', 'icon': 'local_shipping', 'variant': 'info'}
        if order.delivery_method == DeliveryTypeChoices.CITY_COURIER:
            return {'label': 'Курьер по городу', 'icon': 'moped', 'variant': 'info'}
        return {'label': 'Выдача клиенту', 'icon': 'storefront', 'variant': 'primary'}

    def _build_receive_groups(self, request, units, statuses, delivery_methods):
        """Группирует единицы приёмки по заказу и считает прогресс «принято X из Y»."""
        from collections import OrderedDict

        order_ids = {unit.order_id for unit in units}
        scoped = FulfillmentUnit.objects.filter(
            order_id__in=order_ids,
            delivery_method__in=delivery_methods,
            network_pickup_point_id__isnull=False,
        )
        scoped = _filter_by_pickup_unit_scope(request, scoped, 'network_pickup_point_id')

        totals = dict(scoped.values('order_id').annotate(total=Count('id')).values_list('order_id', 'total'))
        pending = dict(
            scoped.filter(status__in=statuses)
            .values('order_id')
            .annotate(total=Count('id'))
            .values_list('order_id', 'total')
        )

        groups = OrderedDict()
        for unit in units:
            group = groups.get(unit.order_id)
            if group is None:
                total = totals.get(unit.order_id, 0)
                received = max(total - pending.get(unit.order_id, 0), 0)
                group = {
                    'order': unit.order,
                    'units': [],
                    'total': total,
                    'received': received,
                    'percent': round(received / total * 100) if total else 0,
                    'delivery': self._delivery_meta(unit.order),
                }
                groups[unit.order_id] = group
            group['units'].append(unit)
        return list(groups.values())

    def _receive_accept_all(self, request, statuses, delivery_methods):
        """Массовая приёмка всех переданных единиц (кнопка «Принять все» по заказу)."""
        unit_ids = [value for value in request.POST.getlist('unit_id') if value.isdigit()]
        accepted = 0
        accepted_order_ids = set()
        with transaction.atomic():
            for unit_id in unit_ids:
                try:
                    unit = self._get_workplace_unit(request, unit_id, statuses, delivery_methods)
                except FulfillmentUnit.DoesNotExist:
                    continue
                try:
                    services.require_unit_permission(request.user, unit, services.PickupPointPermission.ORDERS_RECEIVE)
                except PermissionDenied:
                    continue
                if unit.order.status == OrderStatusChoices.CANCELED:
                    continue
                services.set_unit_status(
                    unit=unit,
                    status=FulfillmentUnitStatusChoices.DELIVERED,
                    user=request.user,
                    comment='Товар принят в ПВЗ',
                )
                accepted_order_ids.add(unit.order_id)
                accepted += 1
            for order_id in accepted_order_ids:
                services.set_order_remaining_created_units_to_in_transit(order_id, request.user, timezone.now())
        if accepted:
            self.message_user(request, f'Принято {accepted} ед.', level=messages.SUCCESS)
        else:
            self.message_user(request, 'Нет товаров для приёмки (возможно, уже обработаны).', level=messages.WARNING)
        return self._workplace_redirect(request)

    def receive_view(self, request):
        if not _has_fulfillment_workplace_access(request.user):
            raise PermissionDenied

        statuses = {FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT}
        delivery_methods = {
            DeliveryTypeChoices.NETWORK_PICKUP_POINT,
            DeliveryTypeChoices.TRANSPORT_COMPANY,
            DeliveryTypeChoices.CITY_COURIER,
        }
        if request.method == 'POST':
            action = request.POST.get('action', '')
            if action == 'accept_all':
                return self._receive_accept_all(request, statuses, delivery_methods)
            reason = request.POST.get('reason', '').strip()
            with transaction.atomic():
                try:
                    unit = self._get_workplace_unit(
                        request,
                        request.POST.get('unit_id', ''),
                        statuses,
                        delivery_methods,
                    )
                except FulfillmentUnit.DoesNotExist:
                    self.message_user(request, 'Товар уже обработан или недоступен', level=messages.ERROR)
                    return self._workplace_redirect(request)

                services.require_unit_permission(request.user, unit, services.PickupPointPermission.ORDERS_RECEIVE)
                is_canceled = unit.order.status == OrderStatusChoices.CANCELED
                if is_canceled and action == 'refuse_at_courier':
                    services.refuse_canceled_unit_at_receipt(unit=unit, user=request.user)
                    self.message_user(request, 'Отказ при курьере зафиксирован', level=messages.SUCCESS)
                elif is_canceled and action == 'accept_for_return':
                    services.set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.DELIVERED,
                        user=request.user,
                        comment='Товар отменённого заказа принят для возврата поставщику',
                    )
                    self.message_user(request, 'Товар принят и ожидает возврата поставщику', level=messages.SUCCESS)
                elif is_canceled:
                    self.message_user(request, 'Выберите действие для отменённого заказа', level=messages.ERROR)
                elif action == 'accept':
                    services.set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.DELIVERED,
                        user=request.user,
                        comment='Товар принят в ПВЗ',
                    )
                    services.set_order_remaining_created_units_to_in_transit(
                        unit.order_id, request.user, timezone.now()
                    )
                    self.message_user(request, 'Товар принят', level=messages.SUCCESS)
                elif action == 'reject':
                    if not reason:
                        self.message_user(request, 'Укажите причину отказа или брака', level=messages.ERROR)
                        return self._workplace_redirect(request)
                    services.set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.DAMAGED,
                        user=request.user,
                        comment=reason,
                    )
                    services.set_order_remaining_created_units_to_in_transit(
                        unit.order_id, request.user, timezone.now()
                    )
                    self._save_uploaded_photos(
                        request, unit, FulfillmentAttachmentTypeChoices.RECEIVING_PROBLEM, reason
                    )
                    self.message_user(request, 'Товар отмечен как проблемный', level=messages.SUCCESS)
                else:
                    self.message_user(request, 'Неизвестное действие', level=messages.ERROR)
            return self._workplace_redirect(request)

        units = list(self._get_workplace_queryset(request, statuses, delivery_methods)[:200])
        groups = self._build_receive_groups(request, units, statuses, delivery_methods)
        return self._render_workplace(
            request,
            title='Приемка товаров',
            mode='receive',
            units=units,
            groups=groups,
            empty_message='Нет товаров для приемки.',
        )

    def customer_returns_view(self, request):
        if not _has_fulfillment_workplace_access(request.user):
            raise PermissionDenied

        statuses = {FulfillmentUnitStatusChoices.RETURN_REQUESTED, FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT}
        if request.method == 'POST':
            action = request.POST.get('action', '')
            reason = request.POST.get('reason', '').strip()
            with transaction.atomic():
                try:
                    unit = self._get_workplace_unit(request, request.POST.get('unit_id', ''), statuses)
                except FulfillmentUnit.DoesNotExist:
                    self.message_user(request, 'Возврат уже обработан или недоступен', level=messages.ERROR)
                    return self._workplace_redirect(request)

                services.require_unit_permission(request.user, unit, services.PickupPointPermission.ORDERS_ISSUE)
                if action == 'accept_return':
                    comment = reason or 'Возврат принят от клиента'
                    services.set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.RETURN_PENDING,
                        user=request.user,
                        comment=comment,
                    )
                    self._save_uploaded_photos(request, unit, FulfillmentAttachmentTypeChoices.CUSTOMER_RETURN, comment)
                    self.message_user(request, 'Возврат принят. Возврат денег проводит суперпользователь.')
                elif action == 'reject_return':
                    if not reason:
                        self.message_user(request, 'Укажите причину отказа в возврате', level=messages.ERROR)
                        return self._workplace_redirect(request)
                    services.set_unit_status(
                        unit=unit,
                        status=FulfillmentUnitStatusChoices.RETURN_REJECTED,
                        user=request.user,
                        comment=reason,
                    )
                    self._save_uploaded_photos(request, unit, FulfillmentAttachmentTypeChoices.RETURN_REJECTION, reason)
                    self.message_user(request, 'В возврате отказано', level=messages.SUCCESS)
                else:
                    self.message_user(request, 'Неизвестное действие', level=messages.ERROR)
            return self._workplace_redirect(request)

        units = list(self._get_workplace_queryset(request, statuses)[:200])
        return self._render_workplace(
            request,
            title='Прием возвратов от клиентов',
            mode='customer_returns',
            units=units,
            empty_message='Нет возвратов от клиентов для приемки.',
        )

    def _scoped_supplier_returns(self, request):
        """DRAFT-возвраты, доступные пользователю по его сетевым ПВЗ."""
        queryset = SupplierReturn.objects.filter(status=SupplierReturnStatusChoices.DRAFT)
        return _filter_by_pickup_unit_scope(request, queryset, 'pickup_point_id')

    def _get_supplier_returns(self, request):
        """Согласованные (DRAFT) возвраты с единицами, ожидающими передачи поставщику."""
        pending_units_qs = (
            FulfillmentUnit.objects.filter(status=FulfillmentUnitStatusChoices.RETURN_PENDING)
            .select_related('order', 'order_item', 'product', 'product__brand', 'warehouse', 'network_pickup_point')
            .prefetch_related(Prefetch('product__pictures', queryset=Picture.objects.order_by('sort_order')))
            .order_by('order__number', 'order_item_id', 'unit_number')
        )
        pending_units_qs = _filter_by_pickup_unit_scope(request, pending_units_qs, 'network_pickup_point_id')
        queryset = (
            self._scoped_supplier_returns(request)
            .select_related('warehouse', 'pickup_point')
            .prefetch_related(Prefetch('units', queryset=pending_units_qs, to_attr='pending_units'))
            .order_by('-created_at', '-id')
        )

        query = request.GET.get('q', '').strip()
        if query:
            queryset = queryset.filter(
                Q(warehouse__name__icontains=query)
                | Q(pickup_point__name__icontains=query)
                | Q(act_number__icontains=query)
                | Q(units__order__number__icontains=query)
                | Q(units__product__name__icontains=query)
                | Q(units__product__sku__icontains=query)
            ).distinct()

        # Показываем только документы, в которых остались единицы, ожидающие передачи.
        return [supplier_return for supplier_return in queryset if supplier_return.pending_units]

    def _supplier_return_confirm(self, request):
        return_id = request.POST.get('supplier_return_id', '')
        if not return_id.isdigit():
            self.message_user(request, 'Возврат не найден', level=messages.ERROR)
            return self._workplace_redirect(request)

        unit_ids = [int(value) for value in request.POST.getlist('unit_id') if value.isdigit()]
        with transaction.atomic():
            try:
                supplier_return = (
                    self._scoped_supplier_returns(request).select_for_update(of=('self',)).get(pk=int(return_id))
                )
            except SupplierReturn.DoesNotExist:
                self.message_user(request, 'Возврат уже закрыт или недоступен', level=messages.ERROR)
                return self._workplace_redirect(request)

            units = list(supplier_return.units.filter(pk__in=unit_ids))
            try:
                handed_over = services.confirm_supplier_return_handover(
                    supplier_return=supplier_return, units=units, user=request.user
                )
            except ValidationError as exc:
                self.message_user(request, '; '.join(exc.messages), level=messages.ERROR)
                return self._workplace_redirect(request)
            except PermissionDenied:
                self.message_user(request, 'Недостаточно прав для передачи возврата', level=messages.ERROR)
                return self._workplace_redirect(request)

        self.message_user(request, f'Передано поставщику: {len(handed_over)} ед.', level=messages.SUCCESS)
        return self._workplace_redirect(request)

    def supplier_returns_view(self, request):
        if not _has_fulfillment_workplace_access(request.user):
            raise PermissionDenied

        if request.method == 'POST':
            return self._supplier_return_confirm(request)

        statuses = {FulfillmentUnitStatusChoices.RETURN_PENDING}
        supplier_returns = self._get_supplier_returns(request)

        # Несогласованные единицы: ожидают возврата, но ещё не включены в открытый документ.
        drafted_unit_ids = SupplierReturn.objects.filter(
            status=SupplierReturnStatusChoices.DRAFT, units__isnull=False
        ).values_list('units', flat=True)
        pending_units = list(self._get_workplace_queryset(request, statuses).exclude(pk__in=drafted_unit_ids)[:200])

        return self._render_workplace(
            request,
            title='Возврат поставщику',
            mode='supplier_returns',
            units=pending_units,
            supplier_returns=supplier_returns,
            empty_message='Нет товаров, ожидающих возврата поставщику.',
        )

    def save_model(self, request, obj, form, change):
        if not change or 'status' not in form.changed_data:
            super().save_model(request, obj, form, change)
            return

        unit = FulfillmentUnit.objects.select_related('network_pickup_point', 'order').get(pk=obj.pk)
        if obj.status not in FULFILLMENT_UNIT_ADMIN_STATUSES:
            self.message_user(
                request,
                'Через список единиц можно выполнять только приёмку. Выдачу и отказ оформляйте через заказ.',
                level=messages.ERROR,
            )
            return

        if not services.can_transition_unit(unit.status, obj.status):
            self.message_user(
                request,
                f'Переход «{unit.get_status_display()}» → «{obj.get_status_display()}» недопустим',
                level=messages.ERROR,
            )
            return

        self._apply_direct_status_change(request, unit, obj.status, obj.comment)

    def _apply_direct_status_change(self, request, unit: FulfillmentUnit, status: str, comment: str = '') -> None:
        if status not in FULFILLMENT_UNIT_ADMIN_STATUSES:
            raise PermissionDenied('Через список единиц можно выполнять только приёмку')
        if status == FulfillmentUnitStatusChoices.DAMAGED and not comment.strip():
            raise PermissionDenied('Укажите причину отмены или брака')

        services.require_unit_permission(request.user, unit, services.PickupPointPermission.ORDERS_RECEIVE)
        services.set_unit_status(unit=unit, status=status, user=request.user, comment=comment)

    @admin.display(description='Заказ', ordering='order__number')
    def order_list_link(self, obj):
        return format_html(
            '<a href="{}">{}</a>', _unit_changelist_url({'order__id__exact': obj.order_id}), obj.order.number
        )

    @admin.display(description='Единица', ordering='id')
    def unit_list_link(self, obj):
        return f'#{obj.pk} / ед. {obj.unit_number}'

    @admin.display(description='Клиент', ordering='order__customer')
    def customer_display(self, obj):
        return obj.order.customer

    @admin.display(description='Поставщик', ordering='warehouse')
    def supplier_display(self, obj):
        return obj.warehouse or '—'

    @admin.display(description='Возврат денег', ordering='customer_refunded_at')
    def customer_refund_status(self, obj):
        if 0 < obj.customer_refunded_amount < obj.retail_amount:
            return f'Частично: {obj.customer_refunded_amount} из {obj.retail_amount} руб.'
        if obj.customer_refunded_at:
            return 'Возвращено'
        if obj.status in {
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURNED,
            FulfillmentUnitStatusChoices.RETURN_WAIVED,
        }:
            return 'Нужно вернуть'
        return '—'

    @action(description='Принять возврат ТК', icon='inventory', variant=ActionVariant.WARNING)
    def accept_carrier_return(self, request, obj: FulfillmentUnit):
        if not self.has_accept_carrier_return_permission(request, obj):
            self.message_user(request, 'Принять возврат ТК можно только для единицы в статусе «Возвращается от ТК».')
            return HttpResponseRedirect(request.path)

        services.set_unit_status(
            unit=obj,
            status=FulfillmentUnitStatusChoices.RETURN_PENDING,
            user=request.user,
            comment='Возврат от перевозчика принят',
        )
        self.message_user(request, 'Возврат от ТК принят. Единица ожидает возврата поставщику.', level=messages.SUCCESS)
        return HttpResponseRedirect(request.path)

    def has_accept_carrier_return_permission(self, request, obj=None):
        return bool(
            obj is not None
            and obj.status == FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER
            and services.can_access_unit(request.user, obj, services.PickupPointPermission.ORDERS_RECEIVE)
        )

    @admin.display(description='Назначение')
    def destination_display(self, obj):
        return obj.destination_display

    @admin.display(description='Розничная цена')
    def retail_amount(self, obj):
        return obj.retail_amount

    @admin.display(description='Маржа')
    def profit_amount(self, obj):
        return obj.profit_amount


@admin.register(FulfillmentEvent)
class FulfillmentEventAdmin(BaseModelAdmin):
    list_display = ('id', 'unit', 'event_type', 'from_status', 'to_status', 'created_by', 'happened_at')
    list_display_links = ('id',)
    list_filter = (
        ('event_type', ChoicesDropdownFilter),
        ('to_status', ChoicesDropdownFilter),
        ('created_by', AutocompleteSelectMultipleFilter),
        ('happened_at', RangeDateTimeFilter),
    )
    list_select_related = (
        'unit',
        'unit__order',
        'unit__order__city',
        'unit__order__customer',
        'unit__product',
        'unit__product__brand',
        'created_by',
    )
    autocomplete_fields = ('unit', 'created_by')
    search_fields = ('id', 'unit__order__number', 'unit__product__name', 'comment')
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'happened_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(FulfillmentAttachment)
class FulfillmentAttachmentAdmin(BaseModelAdmin):
    list_display = ('id', 'unit', 'attachment_type', 'uploaded_by', 'created_at')
    list_display_links = ('id', 'unit')
    list_filter = (
        ('attachment_type', ChoicesDropdownFilter),
        ('uploaded_by', AutocompleteSelectMultipleFilter),
        ('created_at', RangeDateTimeFilter),
    )
    list_select_related = (
        'unit',
        'unit__order',
        'unit__order__city',
        'unit__order__customer',
        'unit__product',
        'unit__product__brand',
        'uploaded_by',
    )
    autocomplete_fields = ('unit', 'uploaded_by')
    search_fields = (
        'id',
        'unit__order__number',
        'unit__product__name',
        'unit__product__sku',
        'comment',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'


class SupplierReturnAdminForm(forms.ModelForm):
    # M2M units ещё не сохранены на add-форме, поэтому эту проверку нельзя перенести в SupplierReturn.clean().
    class Meta:
        model = SupplierReturn
        fields = '__all__'  # noqa: DJ007

    def clean(self):
        cleaned = super().clean()
        pickup_point = cleaned.get('pickup_point')
        warehouse = cleaned.get('warehouse')
        units = cleaned.get('units')
        if not units:
            self.add_error(
                'units',
                'Сначала оформите возврат товара из заказа, затем выберите появившуюся единицу.',
            )
            return cleaned

        errors = []
        for unit in units:
            if unit.status != FulfillmentUnitStatusChoices.RETURN_PENDING:
                errors.append(f'Юнит #{unit.pk}: не в статусе «Ожидает возврата поставщику».')
                continue
            if pickup_point and unit.network_pickup_point_id != pickup_point.pk:
                errors.append(f'Юнит #{unit.pk}: относится к другому ПВЗ.')
            if warehouse and unit.warehouse_id != warehouse.pk:
                errors.append(f'Юнит #{unit.pk}: относится к другому поставщику.')
            in_other_return = (
                SupplierReturn.objects.filter(units=unit, status=SupplierReturnStatusChoices.DRAFT)
                .exclude(pk=self.instance.pk)
                .exists()
            )
            if in_other_return:
                errors.append(f'Юнит #{unit.pk}: уже включён в другой открытый возврат.')

        if errors:
            raise ValidationError({'units': errors})
        return cleaned


@admin.register(SupplierReturn)
class SupplierReturnAdmin(BaseModelAdmin):
    form = SupplierReturnAdminForm
    list_display = ('id', 'warehouse', 'pickup_point', 'status', 'units_count', 'act_number', 'created_at')
    list_display_links = ('id',)
    list_filter = (
        ('status', ChoicesDropdownFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('created_at', RangeDateTimeFilter),
    )
    list_select_related = ('warehouse', 'pickup_point', 'created_by', 'completed_by')
    autocomplete_fields = ('pickup_point', 'warehouse', 'units')
    search_fields = ('id', 'warehouse__name', 'pickup_point__name', 'pickup_point__address', 'act_number')
    readonly_fields = ('id', 'status', 'created_by', 'completed_by', 'completed_at', 'created_at', 'updated_at')
    fieldsets = (
        ('Документ', {'fields': ('pickup_point', 'warehouse', 'status')}),
        ('Позиции к возврату', {'fields': ('units',)}),
        ('Акт возврата', {'fields': (('act_document', 'act_number', 'act_date'),)}),
        ('Передача поставщику', {'fields': (('completed_by', 'completed_at'),)}),
        ('Комментарий', {'fields': ('comment',)}),
        ('Служебное', {'fields': (('id', 'created_by', 'is_active'), ('created_at', 'updated_at'))}),
    )
    date_hierarchy = 'created_at'

    @admin.display(description='Позиций')
    def units_count(self, obj):
        return obj.units.count()

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('units')

    def has_module_permission(self, request):
        return bool(getattr(request.user, 'is_active', False) and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if change:
            return

        from order.notifications import notify_pvz_managers_supplier_return_created

        supplier_return_id = form.instance.pk
        transaction.on_commit(lambda: notify_pvz_managers_supplier_return_created(supplier_return_id))
