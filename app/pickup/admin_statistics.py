from datetime import time, datetime, timedelta

from django import forms
from django.urls import reverse
from django.utils import timezone
from django.db.models import F, Q, Sum, Count, OuterRef, Subquery
from django.views.generic import TemplateView
from django.db.models.functions import Coalesce, Greatest

from geo.models import City
from order.models import OrderItem, CARRIER_DELIVERY_METHODS
from pickup.models import (
    PickupPoint,
    PickupServiceCharge,
    PickupServiceChargeTypeChoices,
    PickupServiceChargeStatusChoices,
)
from fulfillment.models import FulfillmentUnit, FulfillmentEvent, FulfillmentUnitStatusChoices

from unfold.views import UnfoldModelAdminViewMixin
from unfold.widgets import UnfoldAdminDateWidget, UnfoldAdminSelectWidget


class ChargeStatisticsFilterForm(forms.Form):
    start_date = forms.DateField(label='С', widget=UnfoldAdminDateWidget())
    end_date = forms.DateField(label='По', widget=UnfoldAdminDateWidget())
    city = forms.ModelChoiceField(
        label='Город',
        queryset=City.objects.none(),
        required=False,
        empty_label='Все города',
        widget=UnfoldAdminSelectWidget(),
    )
    pickup_point = forms.ModelChoiceField(
        label='ПВЗ',
        queryset=PickupPoint.objects.none(),
        required=False,
        empty_label='Все ПВЗ',
        widget=UnfoldAdminSelectWidget(),
    )

    def __init__(self, *args, pickup_points, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['city'].queryset = City.objects.filter(pk__in=pickup_points.values('city_id')).order_by('name')
        self.fields['pickup_point'].queryset = pickup_points

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('start_date'), cleaned.get('end_date')
        if start and end and (end < start or (end - start).days >= 366):
            raise forms.ValidationError('Выберите период от 1 до 366 дней')
        city, point = cleaned.get('city'), cleaned.get('pickup_point')
        if city and point and point.city_id != city.pk:
            raise forms.ValidationError('Выбранный ПВЗ находится в другом городе')
        return cleaned


def charge_metrics():
    return {
        'accrued': Coalesce(Sum('amount', filter=Q(status=PickupServiceChargeStatusChoices.ACCRUED)), 0),
        'issue': Coalesce(
            Sum(
                'amount',
                filter=Q(
                    status=PickupServiceChargeStatusChoices.ACCRUED, charge_type=PickupServiceChargeTypeChoices.ISSUE
                ),
            ),
            0,
        ),
        'supplier_return': Coalesce(
            Sum(
                'amount',
                filter=Q(
                    status=PickupServiceChargeStatusChoices.ACCRUED,
                    charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN,
                ),
            ),
            0,
        ),
        'pending': Coalesce(Sum('amount', filter=Q(status=PickupServiceChargeStatusChoices.PENDING)), 0),
        'canceled': Coalesce(Sum('amount', filter=Q(status=PickupServiceChargeStatusChoices.CANCELED)), 0),
        'charges': Count('pk', filter=Q(status=PickupServiceChargeStatusChoices.ACCRUED)),
        'charge_basis': Coalesce(
            Sum(
                'basis_amount_snapshot',
                filter=Q(
                    status=PickupServiceChargeStatusChoices.ACCRUED,
                    charge_type=PickupServiceChargeTypeChoices.ISSUE,
                ),
            ),
            0,
        ),
    }


def issued_metrics(prefix='', metric_prefix=''):
    return {
        f'{metric_prefix}orders': Count(f'{prefix}order_id', distinct=True),
        f'{metric_prefix}items': Count('pk'),
        f'{metric_prefix}turnover': Coalesce(
            Sum(
                Greatest(
                    Coalesce(F(f'{prefix}order_item__retail_price_snapshot'), 0)
                    - F(f'{prefix}order_item__discount_snapshot'),
                    0,
                )
            ),
            0,
        ),
    }


def employee_rows(units, shipments, charges):
    """Объединяет выдачи и начисления по сотруднику и ПВЗ без размножения сумм через JOIN"""
    rows = {}
    for queryset, user_field, point_field, metrics in (
        (units, 'issued_by', 'network_pickup_point', issued_metrics()),
        (shipments, 'created_by', 'unit__network_pickup_point', issued_metrics('unit__', 'shipped_')),
        (charges, 'created_by', 'pickup_point', charge_metrics()),
    ):
        groups = queryset.values(
            f'{point_field}_id',
            f'{point_field}__name',
            f'{point_field}__city__name',
            f'{user_field}_id',
            f'{user_field}__first_name',
            f'{user_field}__last_name',
            f'{user_field}__username',
        ).order_by()
        grouped = groups.annotate(**metrics)
        for group in grouped:
            key = (group[f'{point_field}_id'], group[f'{user_field}_id'])
            name = ' '.join(filter(None, (group[f'{user_field}__last_name'], group[f'{user_field}__first_name'])))
            row = rows.setdefault(
                key,
                {
                    'name': name or group[f'{user_field}__username'] or 'Без сотрудника',
                    'point': group[f'{point_field}__name'],
                    'city': group[f'{point_field}__city__name'],
                    'orders': 0,
                    'items': 0,
                    'turnover': 0,
                    'accrued': 0,
                    'issue': 0,
                    'supplier_return': 0,
                    'shipped_orders': 0,
                    'shipped_items': 0,
                    'shipped_turnover': 0,
                },
            )
            row.update({metric: group[metric] for metric in metrics})
    return sorted(rows.values(), key=lambda row: (-row['accrued'], row['city'], row['point'], row['name']))


class PickupChargeStatisticsView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Статистика начислений ПВЗ'
    permission_required = ()
    template_name = 'admin/pickup/pickupservicecharge/statistics.html'

    def has_permission(self):
        return self.request.user.is_superuser or PickupPoint.objects.filter(owner=self.request.user).exists()

    def get_context_data(self, **kwargs):
        """Формирует финансовую статистику только по принадлежащим владельцу ПВЗ"""
        context = super().get_context_data(**kwargs)
        points = PickupPoint.objects.select_related('city').order_by('city__name', 'name', 'pk')
        if not self.request.user.is_superuser:
            points = points.filter(owner=self.request.user)
        today = timezone.localdate()
        form = ChargeStatisticsFilterForm(
            self.request.GET or {'start_date': today - timedelta(days=29), 'end_date': today},
            pickup_points=points,
        )
        context.update(filter_form=form, changelist_url=reverse('admin:pickup_pickupservicecharge_changelist'))
        if not form.is_valid():
            return context
        if form.cleaned_data['city']:
            points = points.filter(city=form.cleaned_data['city'])
        if form.cleaned_data['pickup_point']:
            points = points.filter(pk=form.cleaned_data['pickup_point'].pk)
        start = timezone.make_aware(datetime.combine(form.cleaned_data['start_date'], time.min))
        end = timezone.make_aware(datetime.combine(form.cleaned_data['end_date'] + timedelta(days=1), time.min))
        units = FulfillmentUnit.objects.filter(
            network_pickup_point__in=points,
            issued_at__gte=start,
            issued_at__lt=end,
        ).exclude(order__delivery_method__in=CARRIER_DELIVERY_METHODS)
        charges = PickupServiceCharge.objects.filter(
            pickup_point__in=points, calculated_at__gte=start, calculated_at__lt=end
        )
        shipment_events = FulfillmentEvent.objects.filter(
            unit__network_pickup_point__in=points,
            unit__order__delivery_method__in=CARRIER_DELIVERY_METHODS,
            to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
            happened_at__gte=start,
            happened_at__lt=end,
        )
        # Одна единица считается один раз за период даже при повторной передаче ТК
        first_shipment = shipment_events.filter(unit_id=OuterRef('unit_id')).order_by('happened_at', 'pk')
        shipments = shipment_events.filter(pk=Subquery(first_shipment.values('pk')[:1]))
        totals = units.aggregate(**issued_metrics()) | charges.aggregate(**charge_metrics())
        totals.update(shipments.aggregate(**issued_metrics('unit__', 'shipped_')))
        totals['processed_turnover'] = totals['turnover'] + totals['shipped_turnover']
        # Полная стоимость заказа учитывается один раз независимо от числа выдач и начислений
        totals['order_total'] = OrderItem.objects.filter(
            Q(order_id__in=units.values('order_id')) | Q(order_id__in=shipments.values('unit__order_id')),
        ).aggregate(
            total=Coalesce(
                Sum(Greatest(Coalesce(F('retail_price_snapshot'), 0) - F('discount_snapshot'), 0) * F('quantity')), 0
            ),
        )['total']
        point_stats = {
            point.pk: {
                'name': point.name,
                'city': point.city.name,
                **dict.fromkeys(issued_metrics() | issued_metrics('unit__', 'shipped_') | charge_metrics(), 0),
            }
            for point in points
        }
        for queryset, point_field, metrics in (
            (units, 'network_pickup_point_id', issued_metrics()),
            (shipments, 'unit__network_pickup_point_id', issued_metrics('unit__', 'shipped_')),
            (charges, 'pickup_point_id', charge_metrics()),
        ):
            for row in queryset.order_by().values(point_field).annotate(**metrics):
                point_stats[row[point_field]].update({metric: row[metric] for metric in metrics})
        context.update(
            totals=totals,
            point_rows=list(point_stats.values()),
            staff_rows=employee_rows(units, shipments, charges),
        )
        return context
