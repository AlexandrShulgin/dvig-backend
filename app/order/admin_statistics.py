import json

from datetime import time, datetime, timedelta
from statistics import median
from urllib.parse import urlencode

from django import forms
from django.urls import reverse
from django.utils import timezone
from django.db.models import F, Q, Max, Sum, Count, IntegerField, ExpressionWrapper
from django.views.generic import TemplateView
from django.core.exceptions import ValidationError
from django.db.models.functions import TruncDate
from django.contrib.admin.widgets import AutocompleteSelectMultiple

from geo.models import City
from pickup.models import (
    PickupPoint,
    PickupServiceCharge,
    PickupServiceChargeTypeChoices,
    PickupServiceChargeStatusChoices,
)
from seller.models import Seller
from payment.models import (
    OrderPayment,
    PaymentTypeChoices,
    PaymentStatusChoices,
    PaymentProviderChoices,
)
from fulfillment.models import (
    FulfillmentUnit,
    FulfillmentUnitStatusChoices,
    FulfillmentReturnReasonTypeChoices,
)

from .models import (
    Order,
    OrderItem,
    OrderSource,
    OrderStatusChoices,
    DeliveryTypeChoices,
    OrderItemStatusChoices,
    TransportCompanyChoices,
    CARRIER_DELIVERY_METHODS,
)

from unfold.views import UnfoldModelAdminViewMixin
from unfold.widgets import UnfoldAdminDateWidget, UnfoldAdminSelectWidget


class OptionalAutocompleteSelectMultiple(AutocompleteSelectMultiple):
    def value_from_datadict(self, data, files, name):
        return [value for value in super().value_from_datadict(data, files, name) if value]


class OrderStatisticsFilterForm(forms.Form):
    start_date = forms.DateField(label='С', widget=UnfoldAdminDateWidget())
    end_date = forms.DateField(label='По', widget=UnfoldAdminDateWidget())
    pickup_point = forms.ModelMultipleChoiceField(
        label='ПВЗ',
        queryset=PickupPoint.objects.none(),
        required=False,
    )
    seller = forms.ModelMultipleChoiceField(
        label='Продавцы',
        queryset=Seller.objects.none(),
        required=False,
    )
    source = forms.ModelChoiceField(
        label='Источник',
        queryset=OrderSource.objects.none(),
        required=False,
        empty_label='Все источники',
        widget=UnfoldAdminSelectWidget(),
    )
    city = forms.ModelMultipleChoiceField(
        label='Города',
        queryset=City.objects.none(),
        required=False,
    )
    delivery_method = forms.ChoiceField(
        label='Доставка',
        choices=(('', 'Все способы'), *DeliveryTypeChoices.choices),
        required=False,
        widget=UnfoldAdminSelectWidget(),
    )
    payment_type = forms.ChoiceField(
        label='Тип оплаты',
        choices=(('', 'Все типы'), *PaymentTypeChoices.choices),
        required=False,
        widget=UnfoldAdminSelectWidget(),
    )
    payment_provider = forms.ChoiceField(
        label='Провайдер оплаты',
        choices=(('', 'Все провайдеры'), *PaymentProviderChoices.choices),
        required=False,
        widget=UnfoldAdminSelectWidget(),
    )

    def __init__(self, *args, **kwargs):
        admin_site = kwargs.pop('admin_site')
        super().__init__(*args, **kwargs)
        self.fields['pickup_point'].queryset = PickupPoint.objects.order_by('city__name', 'name')
        self.fields['seller'].queryset = Seller.objects.order_by('name')
        self.fields['source'].queryset = OrderSource.objects.order_by('name')
        self.fields['city'].queryset = City.objects.order_by('name')
        autocomplete_fields = {
            'pickup_point': ('network_pickup_point', 'Все ПВЗ'),
            'seller': ('seller', 'Все продавцы'),
            'city': ('city', 'Все города'),
        }
        for form_field, (order_field, placeholder) in autocomplete_fields.items():
            field = self.fields[form_field]
            field.widget = OptionalAutocompleteSelectMultiple(
                Order._meta.get_field(order_field),
                admin_site,
                attrs={
                    'class': 'unfold-filter-autocomplete',
                    'data-placeholder': placeholder,
                },
            )
            field.widget.choices = field.choices

    def clean(self):
        """Ограничивает период статистики одним годом"""

        cleaned_data = super().clean()
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')
        if start_date and end_date and end_date < start_date:
            raise ValidationError('Дата окончания не может быть раньше даты начала')
        if start_date and end_date and (end_date - start_date).days >= 366:
            raise ValidationError('Период не может быть больше 366 дней')
        return cleaned_data


class OrderStatisticsView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Статистика заказов'
    permission_required = ()
    template_name = 'admin/order/order/statistics.html'

    def has_permission(self):
        return self.request.user.is_superuser

    @staticmethod
    def _date_bounds(start_date, end_date):
        current_timezone = timezone.get_current_timezone()
        start_at = timezone.make_aware(datetime.combine(start_date, time.min), current_timezone)
        end_at = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min), current_timezone)
        return start_at, end_at, current_timezone

    @staticmethod
    def _percent(value, total):
        return round(value * 100 / total, 1) if total else 0

    @staticmethod
    def _duration(value):
        if value is None:
            return '—'
        hours = round(value / 3600, 1)
        return f'{hours} ч' if hours < 48 else f'{round(hours / 24, 1)} дн.'

    @staticmethod
    def _delta(current, previous):
        if not previous:
            return None
        return round((current - previous) * 100 / previous, 1)

    def _orders(self, start_at, end_at, filters):
        orders = Order.objects.filter(is_active=True)
        if start_at is not None:
            orders = orders.filter(created_at__gte=start_at)
        if end_at is not None:
            orders = orders.filter(created_at__lt=end_at)
        mapping = {
            'pickup_point': 'network_pickup_point',
            'seller': 'seller',
            'source': 'source',
            'city': 'city',
            'delivery_method': 'delivery_method',
        }
        for key, field in mapping.items():
            value = filters.get(key)
            if value:
                lookup = f'{field}__in' if key in {'pickup_point', 'seller', 'city'} else field
                orders = orders.filter(**{lookup: value})
        if filters.get('payment_type') or filters.get('payment_provider'):
            orders = orders.filter(pk__in=self._payment_order_ids(filters))
        return orders.distinct()

    @staticmethod
    def _payment_order_ids(filters):
        payments = OrderPayment.objects.filter(is_active=True)
        if filters.get('payment_type'):
            payments = payments.filter(payment_type=filters['payment_type'])
        if filters.get('payment_provider'):
            payments = payments.filter(provider=filters['payment_provider'])
        return payments.values('order_id')

    def _event_queryset(self, queryset, filters, order_prefix='order__'):
        mapping = {
            'pickup_point': 'network_pickup_point',
            'seller': 'seller',
            'source': 'source',
            'city': 'city',
            'delivery_method': 'delivery_method',
        }
        for key, field in mapping.items():
            value = filters.get(key)
            if value:
                lookup = (
                    f'{order_prefix}{field}__in'
                    if key in {'pickup_point', 'seller', 'city'}
                    else f'{order_prefix}{field}'
                )
                queryset = queryset.filter(**{lookup: value})
        if filters.get('payment_type') or filters.get('payment_provider'):
            queryset = queryset.filter(**{f'{order_prefix}pk__in': self._payment_order_ids(filters)})
        return queryset.distinct()

    def _payments(self, filters):
        payments = self._event_queryset(OrderPayment.objects.filter(is_active=True), filters)
        if filters.get('payment_type'):
            payments = payments.filter(payment_type=filters['payment_type'])
        if filters.get('payment_provider'):
            payments = payments.filter(provider=filters['payment_provider'])
        return payments

    def _summary(self, start_at, end_at, filters):
        orders = self._orders(start_at, end_at, filters)
        payments = self._payments(filters)
        paid_statuses = (
            PaymentStatusChoices.PAID,
            PaymentStatusChoices.PARTIALLY_REFUNDED,
            PaymentStatusChoices.REFUNDED,
        )
        paid = payments.filter(status__in=paid_statuses, paid_at__gte=start_at, paid_at__lt=end_at)
        refunds = payments.filter(refunded_at__gte=start_at, refunded_at__lt=end_at)
        units = self._event_queryset(FulfillmentUnit.objects.filter(is_active=True), filters)
        issued = units.filter(issued_at__gte=start_at, issued_at__lt=end_at)
        charges = PickupServiceCharge.objects.filter(
            status=PickupServiceChargeStatusChoices.ACCRUED,
            charge_type=PickupServiceChargeTypeChoices.ISSUE,
            calculated_at__gte=start_at,
            calculated_at__lt=end_at,
        )
        if filters.get('pickup_point'):
            charges = charges.filter(pickup_point__in=filters['pickup_point'])
        if filters.get('seller'):
            charges = charges.filter(seller__in=filters['seller'])
        charges = self._event_queryset(charges, filters, order_prefix='order__')

        issued_revenue = (
            issued.aggregate(total=Sum(F('order_item__retail_price_snapshot') - F('order_item__discount_snapshot')))[
                'total'
            ]
            or 0
        )
        issued_cost = issued.aggregate(total=Sum('order_item__wholesale_price_snapshot'))['total'] or 0
        pickup_cost = charges.aggregate(total=Sum('amount'))['total'] or 0
        delivery_orders = orders.filter(status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY)
        delivery_units = FulfillmentUnit.objects.filter(
            is_active=True,
            order__in=delivery_orders,
            status=FulfillmentUnitStatusChoices.IN_DELIVERY,
        )
        delivery_revenue = (
            delivery_units.aggregate(
                total=Sum(F('order_item__retail_price_snapshot') - F('order_item__discount_snapshot'))
            )['total']
            or 0
        )
        delivery_cost = delivery_units.aggregate(total=Sum('order_item__wholesale_price_snapshot'))['total'] or 0
        delivery_pickup_cost = (
            PickupServiceCharge.objects.filter(
                order__in=delivery_orders,
                status=PickupServiceChargeStatusChoices.ACCRUED,
                charge_type=PickupServiceChargeTypeChoices.ISSUE,
            ).aggregate(total=Sum('amount'))['total']
            or 0
        )
        gross_profit = issued_revenue - issued_cost - pickup_cost
        paid_amount = paid.aggregate(total=Sum('paid_amount'))['total'] or 0
        refunded_amount = refunds.aggregate(total=Sum('refunded_amount'))['total'] or 0
        paid_order_ids = (
            self._payments(filters)
            .filter(
                status__in=paid_statuses,
                paid_at__isnull=False,
            )
            .values('order_id')
        )
        paid_cohort = orders.filter(pk__in=paid_order_ids)
        received_cohort = orders.annotate(
            unit_count=Count('fulfillment_units'),
            received_count=Count('fulfillment_units', filter=Q(fulfillment_units__received_at__isnull=False)),
        ).filter(unit_count__gt=0, received_count=F('unit_count'))
        issued_orders = issued.values('order_id').distinct().count()
        order_count = orders.count()
        item_count = (
            OrderItem.objects.filter(order__in=orders)
            .exclude(status__in=(OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED))
            .aggregate(total=Sum('quantity'))['total']
            or 0
        )
        return {
            'orders': orders,
            'order_count': order_count,
            'item_count': item_count,
            'gmv': orders.aggregate(total=Sum('total_snapshot'))['total'] or 0,
            'confirmed': orders.filter(
                Q(confirmed_at__isnull=False) | ~Q(status__in=(OrderStatusChoices.NEW, OrderStatusChoices.CANCELED))
            ).count(),
            'paid_orders': paid_cohort.count(),
            'received_cohort': received_cohort.count(),
            'ready_cohort': orders.filter(ready_at__isnull=False).count(),
            'completed': orders.filter(status=OrderStatusChoices.COMPLETED).count(),
            'canceled': orders.filter(status=OrderStatusChoices.CANCELED).count(),
            'issued_orders': issued_orders,
            'issued_cohort': orders.filter(fulfillment_units__issued_at__isnull=False).distinct().count(),
            'issued_units': issued.count(),
            'paid_amount': paid_amount,
            'refunded_amount': refunded_amount,
            'net_cash': paid_amount - refunded_amount,
            'issued_revenue': issued_revenue,
            'issued_cost': issued_cost,
            'pickup_cost': pickup_cost,
            'gross_profit': gross_profit,
            'gross_margin': self._percent(gross_profit, issued_revenue),
            'delivery_orders': delivery_orders.count(),
            'delivery_profit': delivery_revenue - delivery_cost - delivery_pickup_cost,
            'conversion': self._percent(paid_cohort.count(), order_count),
            'cancellation_rate': self._percent(orders.filter(status=OrderStatusChoices.CANCELED).count(), order_count),
            'average_check': round(paid_amount / paid.values('order_id').distinct().count()) if paid.exists() else 0,
            'issued': issued,
            'payments': payments,
            'charges': charges,
        }

    def _card(self, title, value, previous, *, suffix='', description='', inverse=False):
        delta = self._delta(value, previous)
        return {
            'title': title,
            'value': value,
            'suffix': suffix,
            'description': description,
            'delta': delta,
            'has_delta': delta is not None,
            'delta_good': delta is not None and ((delta <= 0) if inverse else (delta >= 0)),
        }

    @staticmethod
    def _daily(queryset, date_field, value):
        return {
            row['day']: row['total'] or 0
            for row in queryset.annotate(day=TruncDate(date_field)).values('day').annotate(total=value).order_by('day')
        }

    def _charts(self, summary, start_date, end_date):
        days = [start_date + timedelta(days=offset) for offset in range((end_date - start_date).days + 1)]
        orders = self._daily(summary['orders'], 'created_at', Count('pk'))
        issued = self._daily(summary['issued'], 'issued_at', Count('order_id', distinct=True))
        paid = self._daily(
            summary['payments'].filter(paid_at__date__range=(start_date, end_date)),
            'paid_at',
            Sum('paid_amount'),
        )
        refunded = self._daily(
            summary['payments'].filter(refunded_at__date__range=(start_date, end_date)),
            'refunded_at',
            Sum('refunded_amount'),
        )
        issued_cost = self._daily(summary['issued'], 'issued_at', Sum('order_item__wholesale_price_snapshot'))
        pickup_cost = self._daily(summary['charges'], 'calculated_at', Sum('amount'))
        labels = [day.strftime('%d.%m') for day in days]
        return {
            'order_chart_data': json.dumps(
                {
                    'labels': labels,
                    'datasets': [
                        {'label': 'Оформлено', 'data': [orders.get(day, 0) for day in days]},
                        {'label': 'Выдано', 'data': [issued.get(day, 0) for day in days]},
                    ],
                }
            ),
            'cash_chart_data': json.dumps(
                {
                    'labels': labels,
                    'datasets': [
                        {
                            'label': 'Оплачено, руб.',
                            'data': [paid.get(day, 0) for day in days],
                            'backgroundColor': '#22c55e',
                        },
                        {
                            'label': 'Расходы, руб.',
                            'data': [issued_cost.get(day, 0) + pickup_cost.get(day, 0) for day in days],
                            'backgroundColor': '#ef4444',
                        },
                        {
                            'label': 'Возвращено, руб.',
                            'data': [refunded.get(day, 0) for day in days],
                            'backgroundColor': '#f59e0b',
                        },
                    ],
                }
            ),
            'funnel_chart_data': json.dumps(
                {
                    'labels': ['Оформлено', 'Подтверждено', 'Все товары поступили', 'Готово', 'Завершено'],
                    'datasets': [
                        {
                            'label': 'Заказы',
                            'data': [
                                summary['order_count'],
                                summary['confirmed'],
                                summary['received_cohort'],
                                summary['ready_cohort'],
                                summary['completed'],
                            ],
                        }
                    ],
                }
            ),
        }

    def _timings(self, orders):
        rows = list(
            orders.annotate(last_received_at=Max('fulfillment_units__received_at')).values(
                'created_at',
                'confirmed_at',
                'last_received_at',
                'ready_at',
                'transferred_to_delivery_at',
                'completed_at',
            )
        )

        def timing(title, start_field, end_field):
            values = [
                (row[end_field] - row[start_field]).total_seconds()
                for row in rows
                if row[start_field] and row[end_field] and row[end_field] >= row[start_field]
            ]
            return {
                'title': title,
                'average': self._duration(sum(values) / len(values) if values else None),
                'median': self._duration(median(values) if values else None),
            }

        return [
            timing('Оформление → подтверждение', 'created_at', 'confirmed_at'),
            timing('Подтверждение → поступление всех товаров', 'confirmed_at', 'last_received_at'),
            timing('Поступление всех товаров → готовность', 'last_received_at', 'ready_at'),
            timing('Готовность → передача перевозчику', 'ready_at', 'transferred_to_delivery_at'),
            timing('Передача перевозчику → получение клиентом', 'transferred_to_delivery_at', 'completed_at'),
            timing('Оформление → завершение', 'created_at', 'completed_at'),
        ]

    def _backlog(self, filters):
        orders = self._orders(None, None, filters)
        now = timezone.now()
        return [
            {
                'title': 'Новые > 24 ч',
                'value': orders.filter(status=OrderStatusChoices.NEW, created_at__lt=now - timedelta(hours=24)).count(),
            },
            {
                'title': 'Комплектация > 48 ч',
                'value': orders.filter(
                    status__in=(OrderStatusChoices.ASSEMBLING, OrderStatusChoices.AWAITING_ASSEMBLY),
                    created_at__lt=now - timedelta(hours=48),
                ).count(),
            },
            {
                'title': 'Готовы к выдаче > 3 дней',
                'value': orders.filter(
                    status=OrderStatusChoices.READY_FOR_PICKUP, updated_at__lt=now - timedelta(days=3)
                ).count(),
            },
            {
                'title': 'Переданы в доставку > 7 дней',
                'value': orders.filter(
                    status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY, updated_at__lt=now - timedelta(days=7)
                ).count(),
            },
        ]

    def _breakdown(self, orders, field, label_field, labels=None):
        rows = (
            orders.values(field, label_field)
            .annotate(
                orders=Count('pk'),
                gmv=Sum('total_snapshot'),
                canceled=Count('pk', filter=Q(status=OrderStatusChoices.CANCELED)),
                completed=Count('pk', filter=Q(status=OrderStatusChoices.COMPLETED)),
            )
            .order_by('-orders')[:10]
        )
        result = []
        for row in rows:
            label = row[label_field] or 'Не указано'
            if labels:
                label = labels.get(row[field], label)
            result.append(
                {
                    'label': label,
                    'orders': row['orders'],
                    'gmv': row['gmv'] or 0,
                    'completed_rate': self._percent(row['completed'], row['orders']),
                    'canceled_rate': self._percent(row['canceled'], row['orders']),
                }
            )
        return result

    def _delivery_pipeline_rows(self, filters, labels, changelist_url):
        """Собирает текущие деньги в пути по транспортным компаниям"""

        orders = (
            self._orders(None, None, filters)
            .filter(
                status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
                delivery_method__in=CARRIER_DELIVERY_METHODS,
                transport_company_code__isnull=False,
            )
            .exclude(transport_company_code='')
        )
        unit_profit = {
            row['order__transport_company_code']: (row['revenue'] or 0) - (row['cost'] or 0)
            for row in FulfillmentUnit.objects.filter(
                is_active=True,
                order__in=orders,
                status=FulfillmentUnitStatusChoices.IN_DELIVERY,
            )
            .values('order__transport_company_code')
            .annotate(
                revenue=Sum(F('order_item__retail_price_snapshot') - F('order_item__discount_snapshot')),
                cost=Sum('order_item__wholesale_price_snapshot'),
            )
        }
        pickup_cost = {
            row['order__transport_company_code']: row['total'] or 0
            for row in PickupServiceCharge.objects.filter(
                order__in=orders,
                status=PickupServiceChargeStatusChoices.ACCRUED,
                charge_type=PickupServiceChargeTypeChoices.ISSUE,
            )
            .values('order__transport_company_code')
            .annotate(total=Sum('amount'))
        }
        overdue_before = timezone.now() - timedelta(days=7)
        rows = orders.values('transport_company_code').annotate(
            orders=Count('pk'),
            amount=Sum('total_snapshot'),
            overdue=Count('pk', filter=Q(transferred_to_delivery_at__lt=overdue_before)),
        )
        return [
            {
                'label': labels.get(row['transport_company_code'], row['transport_company_code']),
                'orders': row['orders'],
                'amount': row['amount'] or 0,
                'profit': unit_profit.get(row['transport_company_code'], 0)
                - pickup_cost.get(row['transport_company_code'], 0),
                'overdue': row['overdue'],
                'url': f'{changelist_url}?'
                + urlencode(
                    {
                        'status__exact': OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
                        'transport_company_code__exact': row['transport_company_code'],
                    }
                ),
            }
            for row in rows.order_by('-amount')
        ]

    @staticmethod
    def _product_rows(orders, field, label_field):
        revenue = ExpressionWrapper(
            F('quantity') * (F('retail_price_snapshot') - F('discount_snapshot')),
            output_field=IntegerField(),
        )
        cost = ExpressionWrapper(F('quantity') * F('wholesale_price_snapshot'), output_field=IntegerField())
        return list(
            OrderItem.objects.filter(order__in=orders)
            .exclude(status__in=(OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED))
            .values(field, label_field)
            .annotate(units=Sum('quantity'), revenue=Sum(revenue), cost=Sum(cost))
            .annotate(profit=F('revenue') - F('cost'))
            .order_by('-revenue')[:10]
        )

    @staticmethod
    def _payment_rows(orders, field, labels, filters):
        payments = OrderPayment.objects.filter(order__in=orders)
        if filters.get('payment_type'):
            payments = payments.filter(payment_type=filters['payment_type'])
        if filters.get('payment_provider'):
            payments = payments.filter(provider=filters['payment_provider'])
        rows = (
            payments.values(field)
            .annotate(payments=Count('pk'), paid=Sum('paid_amount'), refunded=Sum('refunded_amount'))
            .order_by('-paid')
        )
        return [
            {
                'label': labels.get(row[field], 'Не указано'),
                'payments': row['payments'],
                'paid': row['paid'] or 0,
                'refunded': row['refunded'] or 0,
                'net': (row['paid'] or 0) - (row['refunded'] or 0),
            }
            for row in rows
        ]

    def get_context_data(self, **kwargs):
        """Собирает операционные и финансовые показатели заказов"""

        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        default_start_date = today - timedelta(days=29)
        form = OrderStatisticsFilterForm(
            self.request.GET or None,
            initial={'start_date': default_start_date, 'end_date': today},
            admin_site=self.model_admin.admin_site,
        )
        if form.is_valid():
            start_date = form.cleaned_data['start_date']
            end_date = form.cleaned_data['end_date']
            filters = {key: value for key, value in form.cleaned_data.items() if key not in ('start_date', 'end_date')}
        else:
            start_date, end_date, filters = default_start_date, today, {}
        start_at, end_at, _ = self._date_bounds(start_date, end_date)
        period = end_at - start_at
        current = self._summary(start_at, end_at, filters)
        previous = self._summary(start_at - period, start_at, filters)
        cards = [
            self._card('Оформлено заказов', current['order_count'], previous['order_count']),
            self._card('GMV', current['gmv'], previous['gmv'], suffix=' руб.', description='Сумма оформленных заказов'),
            self._card(
                'Оплачено',
                current['paid_amount'],
                previous['paid_amount'],
                suffix=' руб.',
                description='Платежи по дате оплаты',
            ),
            self._card(
                'Выдано',
                current['issued_revenue'],
                previous['issued_revenue'],
                suffix=' руб.',
                description='Розница выданных единиц',
            ),
            self._card(
                'Валовая прибыль',
                current['gross_profit'],
                previous['gross_profit'],
                suffix=' руб.',
                description='Выдача минус закупка и начисления ПВЗ',
            ),
            self._card(
                'Валовая рентабельность',
                current['gross_margin'],
                None,
                suffix='%',
                description='Валовая прибыль / выдано',
            ),
            self._card(
                'Ожидаемая прибыль',
                current['delivery_profit'],
                None,
                suffix=' руб.',
                description=f'Заказов в пути: {current["delivery_orders"]}; ещё не выданы',
            ),
            self._card(
                'Отменено', current['cancellation_rate'], previous['cancellation_rate'], suffix='%', inverse=True
            ),
        ]
        secondary_cards = [
            {'title': 'Товаров оформлено', 'value': current['item_count']},
            {'title': 'Заказов оплачено', 'value': current['paid_orders']},
            {'title': 'Конверсия в оплату', 'value': current['conversion'], 'suffix': '%'},
            {'title': 'Средний чек', 'value': current['average_check'], 'suffix': ' руб.'},
            {'title': 'Выдано заказов', 'value': current['issued_orders']},
            {'title': 'Выдано единиц', 'value': current['issued_units']},
            {'title': 'Возвраты денег', 'value': current['refunded_amount'], 'suffix': ' руб.'},
            {'title': 'Чистый денежный поток', 'value': current['net_cash'], 'suffix': ' руб.'},
            {'title': 'Себестоимость выдач', 'value': current['issued_cost'], 'suffix': ' руб.'},
            {'title': 'Начислено ПВЗ', 'value': current['pickup_cost'], 'suffix': ' руб.'},
        ]
        refusal_units = self._event_queryset(
            FulfillmentUnit.objects.filter(refused_at__gte=start_at, refused_at__lt=end_at), filters
        )
        returned_units = self._event_queryset(
            FulfillmentUnit.objects.filter(return_received_at__gte=start_at, return_received_at__lt=end_at), filters
        )
        reason_labels = dict(FulfillmentReturnReasonTypeChoices.choices)
        return_reasons = [
            {'label': reason_labels.get(row['return_reason_type'], 'Не указано'), 'value': row['total']}
            for row in returned_units.values('return_reason_type').annotate(total=Count('pk')).order_by('-total')
        ]
        delivery_labels = dict(DeliveryTypeChoices.choices)
        transport_labels = dict(TransportCompanyChoices.build_choices())
        carrier_orders = (
            current['orders']
            .filter(
                delivery_method__in=CARRIER_DELIVERY_METHODS,
                transport_company_code__isnull=False,
            )
            .exclude(transport_company_code='')
        )
        changelist_url = reverse('admin:order_order_changelist', current_app=self.model_admin.admin_site.name)
        statistics = {
            'cards': cards,
            'secondary_cards': secondary_cards,
            'period': f'{start_date:%d.%m.%Y} — {end_date:%d.%m.%Y}',
            'status_rows': [
                {'label': label, 'value': current['orders'].filter(status=value).count()}
                for value, label in OrderStatusChoices.choices
            ],
            'timings': self._timings(current['orders']),
            'backlog': self._backlog(filters),
            'quality': [
                {'title': 'Отказы при выдаче', 'value': refusal_units.count()},
                {'title': 'Возвраты клиентов', 'value': returned_units.count()},
                {
                    'title': 'Доля возвратов от выдач',
                    'value': self._percent(returned_units.count(), current['issued_units']),
                    'suffix': '%',
                },
            ],
            'return_reasons': return_reasons,
            'breakdowns': [
                {'title': 'Продавцы', 'rows': self._breakdown(current['orders'], 'seller_id', 'seller__name')},
                {'title': 'Источники', 'rows': self._breakdown(current['orders'], 'source_id', 'source__name')},
                {'title': 'Города', 'rows': self._breakdown(current['orders'], 'city_id', 'city__name')},
                {
                    'title': 'ПВЗ',
                    'rows': self._breakdown(current['orders'], 'network_pickup_point_id', 'network_pickup_point__name'),
                },
                {
                    'title': 'Способы доставки',
                    'rows': self._breakdown(current['orders'], 'delivery_method', 'delivery_method', delivery_labels),
                },
                {
                    'title': 'Транспортные компании',
                    'rows': self._breakdown(
                        carrier_orders,
                        'transport_company_code',
                        'transport_company_code',
                        transport_labels,
                    ),
                },
                {
                    'title': 'Топ-10 городов доставки ТК',
                    'rows': self._breakdown(
                        carrier_orders.filter(delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY),
                        'city_id',
                        'city__name',
                    ),
                },
            ],
            'payment_breakdowns': [
                {
                    'title': 'Типы оплаты',
                    'rows': self._payment_rows(
                        current['orders'], 'payment_type', dict(PaymentTypeChoices.choices), filters
                    ),
                },
                {
                    'title': 'Провайдеры оплаты',
                    'rows': self._payment_rows(
                        current['orders'], 'provider', dict(PaymentProviderChoices.choices), filters
                    ),
                },
            ],
            'delivery_pipeline': self._delivery_pipeline_rows(filters, transport_labels, changelist_url),
            'products': self._product_rows(current['orders'], 'product_id', 'product__name'),
            'categories': self._product_rows(current['orders'], 'product__category_id', 'product__category__name'),
            'chart_options': json.dumps({'responsive': True, 'maintainAspectRatio': False}),
            **self._charts(current, start_date, end_date),
        }
        context.update(
            {
                'changelist_url': changelist_url,
                'filter_form': form,
                'statistics': statistics,
            }
        )
        return context
