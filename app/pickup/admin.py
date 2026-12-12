import json
import base64

from datetime import time, datetime, timedelta

from django import forms
from django.conf import settings
from django.urls import path, reverse
from django.forms import BaseInlineFormSet
from django.utils import timezone
from django.contrib import admin, messages
from django.db.models import Max, Sum, Count
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.admin import display
from django.views.generic import TemplateView
from django.core.exceptions import ValidationError
from django.db.models.functions import TruncDate
from django.contrib.admin.widgets import AutocompleteSelect

from geo.models import City
from common.admin import BaseModelAdmin, SYSTEM_FIELDSET, ImportExportMixin, ReadOnlyTabularInlineModelAdmin
from pickup.models import (
    PickupPoint,
    PickupPointType,
    PickupIssueSession,
    PickupServiceCharge,
    PickupPointMembership,
    PickupPointWorkingHours,
    PickupPointSellerContract,
    PickupServiceChargeStatusChoices,
)
from seller.models import WarehouseDeliverySchedule
from pickup.permissions import (
    PickupPointPermission,
    get_user_pickup_points,
    get_current_pickup_point,
    has_pickup_point_permission,
    filter_by_current_pickup_point,
    CURRENT_PICKUP_POINT_SESSION_KEY,
    PickupPointMembershipStatusChoices,
)
from pickup.admin_statistics import PickupChargeStatisticsView
from services.slides.pickup_points import generate_pickup_points_slide

from unfold.admin import TabularInline
from unfold.enums import ActionVariant
from unfold.views import BaseAutocompleteView, UnfoldModelAdminViewMixin
from unfold.fields import UnfoldAdminAutocompleteModelChoiceField
from unfold.widgets import UnfoldAdminDateWidget, UnfoldAdminSelectWidget
from unfold.decorators import action
from unfold.contrib.filters.admin import (
    RangeNumericFilter,
    RangeDateTimeFilter,
    ChoicesDropdownFilter,
    AutocompleteSelectMultipleFilter,
)


class UniqueWeekdayInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()

        seen_weekdays: set[int] = set()
        for form in self.forms:
            if not hasattr(form, 'cleaned_data'):
                continue
            if form.cleaned_data.get('DELETE'):
                continue
            weekday = form.cleaned_data.get('weekday')
            if weekday is None:
                continue
            if weekday in seen_weekdays:
                raise ValidationError('Нельзя добавить один и тот же день недели больше одного раза.')
            seen_weekdays.add(weekday)


def _has_accessible_pickup_points(user) -> bool:
    return bool(getattr(user, 'is_active', False) and get_user_pickup_points(user).exists())


def _has_pickup_scope(user) -> bool:
    return bool(getattr(user, 'is_active', False) and not user.is_superuser and get_user_pickup_points(user).exists())


def _has_scoped_pickup_permission(user, permission: PickupPointPermission) -> bool:
    if not getattr(user, 'is_active', False):
        return False

    return any(
        has_pickup_point_permission(user, pickup_point, permission) for pickup_point in get_user_pickup_points(user)
    )


class PickupScopedAdminMixin:
    """Ограничивает стандартную админку объектными правами сетевых ПВЗ"""

    allow_object_change = True
    view_permission = PickupPointPermission.POINT_VIEW
    change_permission = PickupPointPermission.POINT_UPDATE
    pickup_point_filter_field = 'pickup_point_id'

    def get_pickup_point(self, obj):
        if hasattr(obj, 'pickup_point_id'):
            return obj.pickup_point
        return obj

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(*self.list_select_related)
        if _has_pickup_scope(request.user):
            return filter_by_current_pickup_point(request, queryset, self.pickup_point_filter_field)

        perm = f'pickup.view_{self.model._meta.model_name}'
        if request.user.has_perm(perm):
            return queryset
        return queryset.none()

    def has_module_permission(self, request):
        return super().has_module_permission(request) or _has_accessible_pickup_points(request.user)

    def has_view_permission(self, request, obj=None):
        if obj is not None and _has_pickup_scope(request.user):
            pickup_point = self.get_pickup_point(obj)
            current_pickup_point = get_current_pickup_point(request)
            return bool(
                current_pickup_point
                and pickup_point.pk == current_pickup_point.pk
                and has_pickup_point_permission(request.user, pickup_point, self.view_permission)
            )
        if super().has_view_permission(request, obj):
            return True
        if obj is None:
            return _has_scoped_pickup_permission(request.user, self.view_permission)

        return has_pickup_point_permission(request.user, self.get_pickup_point(obj), self.view_permission)

    def has_change_permission(self, request, obj=None):
        if obj is not None and _has_pickup_scope(request.user):
            pickup_point = self.get_pickup_point(obj)
            current_pickup_point = get_current_pickup_point(request)
            return bool(
                self.allow_object_change
                and current_pickup_point
                and pickup_point.pk == current_pickup_point.pk
                and has_pickup_point_permission(request.user, pickup_point, self.change_permission)
            )
        if super().has_change_permission(request, obj):
            return True
        if not self.allow_object_change:
            return False
        if obj is None:
            return _has_scoped_pickup_permission(request.user, self.change_permission)

        return has_pickup_point_permission(request.user, self.get_pickup_point(obj), self.change_permission)


class PickupPointWorkingHoursInline(TabularInline):
    model = PickupPointWorkingHours
    fields = ('weekday', 'opens_at', 'closes_at', 'is_closed')
    extra = 0
    formset = UniqueWeekdayInlineFormSet


class PickupPointMembershipInline(TabularInline):
    model = PickupPointMembership
    fields = ('user', 'role', 'status', 'is_active', 'last_used_at')
    autocomplete_fields = ('user',)
    extra = 0
    show_change_link = True
    readonly_fields = ('last_used_at',)


class PickupPointSellerContractInline(ReadOnlyTabularInlineModelAdmin):
    model = PickupPointSellerContract
    fields = (
        'seller',
        'status',
        'issue_fee_calculation',
        'issue_fee_value',
        'return_fee_value',
        'starts_at',
        'ends_at',
    )
    show_change_link = True


class ScheduleWarehouseAutocomplete(AutocompleteSelect):
    def optgroups(self, name, value, attrs=None):
        warehouse = getattr(self, 'selected_warehouse', None)
        if warehouse is None or value != [str(warehouse.pk)]:
            return super().optgroups(name, value, attrs)
        option = self.create_option(name, warehouse.pk, self.choices.field.label_from_instance(warehouse), True, 0)
        return [(None, [option], 0)]


class WarehouseDeliveryScheduleForm(forms.ModelForm):
    class Meta:
        model = WarehouseDeliverySchedule
        fields = (
            'warehouse',
            'weekday',
            'delivery_window_start',
            'delivery_window_end',
            'order_cutoff_time',
            'order_cutoff_day_offset',
            'supports_urgent',
            'is_active',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.warehouse_id:
            self.fields['warehouse'].widget.widget.selected_warehouse = self.instance.warehouse


class WarehouseDeliveryScheduleInline(TabularInline):
    model = WarehouseDeliverySchedule
    form = WarehouseDeliveryScheduleForm
    template = 'admin/pickup/pickuppoint/delivery_schedule_inline.html'
    ordering = ('warehouse__name', 'warehouse_id', 'weekday', 'delivery_window_start', 'pk')
    fields = (
        'warehouse',
        'weekday',
        'delivery_window_start',
        'delivery_window_end',
        'order_cutoff_time',
        'order_cutoff_day_offset',
        'supports_urgent',
        'is_active',
    )
    autocomplete_fields = ('warehouse',)
    extra = 0
    show_change_link = True

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'warehouse':
            kwargs['widget'] = ScheduleWarehouseAutocomplete(db_field, self.admin_site)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('pickup_point', 'warehouse__seller_branch__seller', 'warehouse__seller_branch__city')
        )


class PickupPointMapView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Карта ПВЗ'
    permission_required = ()
    template_name = 'admin/pickup/pickuppoint/map.html'

    def has_permission(self):
        return self.request.user.is_superuser

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        queryset = (
            self.model_admin.get_queryset(self.request)
            .select_related(None)
            .filter(location__isnull=False)
            .select_related('city', 'point_type')
            .only('id', 'name', 'address', 'is_active', 'location', 'city__name', 'point_type__name')
        )
        pickup_points = [
            {
                'id': pickup_point.pk,
                'name': pickup_point.name,
                'address': pickup_point.address,
                'city': pickup_point.city.name,
                'point_type': pickup_point.point_type.name if pickup_point.point_type_id else '',
                'is_active': pickup_point.is_active,
                'lat': pickup_point.location.y,
                'lon': pickup_point.location.x,
                'url': reverse(
                    'admin:pickup_pickuppoint_change',
                    args=[pickup_point.pk],
                    current_app=self.model_admin.admin_site.name,
                ),
            }
            for pickup_point in queryset
        ]
        context.update(
            {
                'changelist_url': reverse(
                    'admin:pickup_pickuppoint_changelist',
                    current_app=self.model_admin.admin_site.name,
                ),
                'slide_generator_url': reverse(
                    'admin:pickup_pickuppoint_generate_slide',
                    current_app=self.model_admin.admin_site.name,
                ),
                'pickup_points': pickup_points,
                'active_count': sum(point['is_active'] for point in pickup_points),
                'inactive_count': sum(not point['is_active'] for point in pickup_points),
                'yandex_maps_api_key': settings.YANDEX_MAPS_API_KEY,
            }
        )
        return context


class PickupPointSlideGeneratorForm(forms.Form):
    city = UnfoldAdminAutocompleteModelChoiceField(
        label='Город',
        queryset=City.objects.none(),
        url_path='admin:pickup_pickuppoint_city_autocomplete',
    )
    provider = forms.ChoiceField(
        label='Картографический сервис',
        choices=(('geoapify', 'Geoapify'), ('2gis', '2ГИС')),
        widget=UnfoldAdminSelectWidget(),
    )

    def __init__(self, *args, request, **kwargs):
        super().__init__(*args, **kwargs)
        if request.method == 'POST':
            self.fields['city'].queryset = City.objects.filter(pk__in=request.POST.getlist('city'), is_city=True)


class PickupCityAutocompleteView(BaseAutocompleteView):
    model = City

    def has_permission(self):
        return self.request.user.is_superuser

    def get_queryset(self):
        queryset = City.objects.filter(is_city=True)
        term = self.request.GET.get('term', '').strip()
        return queryset.filter(name__icontains=term).order_by('name') if term else queryset.none()


class PickupPointSlideGeneratorView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Проверка генерации слайда ПВЗ'
    permission_required = ()
    template_name = 'admin/pickup/pickuppoint/slide_generator.html'

    def has_permission(self):
        return self.request.user.is_superuser

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault('form', PickupPointSlideGeneratorForm(request=self.request))
        context['map_url'] = reverse('admin:pickup_pickuppoint_map', current_app=self.model_admin.admin_site.name)
        return context

    def post(self, request, *args, **kwargs):
        form = PickupPointSlideGeneratorForm(request.POST, request=request)
        image_data = None
        error = None
        if form.is_valid():
            try:
                image = generate_pickup_points_slide(
                    city_id=form.cleaned_data['city'].pk,
                    provider=form.cleaned_data['provider'],
                )
                image_data = base64.b64encode(image).decode('ascii')
            except Exception as exception:
                error = str(exception)
        return self.render_to_response(self.get_context_data(form=form, image_data=image_data, error=error))


class PickupStatisticsFilterForm(forms.Form):
    start_date = forms.DateField(label='С', widget=UnfoldAdminDateWidget())
    end_date = forms.DateField(label='По', widget=UnfoldAdminDateWidget())
    pickup_point = forms.ModelChoiceField(
        label='ПВЗ',
        queryset=PickupPoint.objects.none(),
        required=False,
        empty_label='Все ПВЗ',
        widget=UnfoldAdminSelectWidget(),
    )

    def __init__(self, *args, pickup_points, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['pickup_point'].queryset = pickup_points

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


def _statistics_delta(current: int, previous: int) -> str:
    """Форматирует изменение показателя к предыдущему равному периоду"""

    if not previous:
        return 'Новый результат' if current else 'Без изменений'
    return f'{(current - previous) / previous:+.0%} к предыдущему периоду'


class PickupPointStatisticsView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Статистика ПВЗ'
    permission_required = ()
    template_name = 'admin/pickup/pickuppoint/statistics.html'

    def has_permission(self):
        user = self.request.user
        return user.is_superuser or PickupPoint.objects.filter(owner=user).exists()

    def get_pickup_points(self):
        """Возвращает выбранный в шапке ПВЗ"""

        queryset = PickupPoint.objects.select_related('city', 'owner').order_by('city__name', 'name')
        if self.request.user.is_superuser:
            return queryset
        pickup_point = get_current_pickup_point(self.request)
        return queryset.filter(pk=pickup_point.pk) if pickup_point else queryset.none()

    @staticmethod
    def _staff_rows(unit_queryset, start_at, end_at) -> list[dict]:
        """Собирает активность сотрудников по фактическим операциям за период"""

        from order.models import CARRIER_DELIVERY_METHODS
        from fulfillment.models import FulfillmentEvent, FulfillmentUnitStatusChoices

        stats: dict[int, dict] = {}

        def empty_employee(row, user_field):
            first_name = row[f'{user_field}__first_name'] or ''
            last_name = row[f'{user_field}__last_name'] or ''
            return {
                'name': f'{last_name} {first_name}'.strip() or row[f'{user_field}__username'],
                'received': 0,
                'received_orders': 0,
                'issued': 0,
                'issued_orders': 0,
                'shipped': 0,
                'shipped_orders': 0,
                'refused': 0,
                'returns': 0,
                'returned': 0,
                'last_activity': None,
            }

        actions = (
            ('received_by', 'received_at', 'received'),
            ('issued_by', 'issued_at', 'issued'),
            ('refused_by', 'refused_at', 'refused'),
            ('return_received_by', 'return_received_at', 'returns'),
            ('returned_by', 'returned_at', 'returned'),
        )
        for user_field, date_field, metric in actions:
            metric_queryset = unit_queryset
            if metric == 'issued':
                metric_queryset = metric_queryset.exclude(order__delivery_method__in=CARRIER_DELIVERY_METHODS)
            rows = (
                metric_queryset.filter(
                    **{
                        f'{user_field}__isnull': False,
                        f'{date_field}__gte': start_at,
                        f'{date_field}__lt': end_at,
                    }
                )
                .values(
                    f'{user_field}_id',
                    f'{user_field}__first_name',
                    f'{user_field}__last_name',
                    f'{user_field}__username',
                )
                .annotate(items=Count('pk'), orders=Count('order_id', distinct=True), last_activity=Max(date_field))
            )
            for row in rows:
                user_id = row[f'{user_field}_id']
                employee = stats.setdefault(user_id, empty_employee(row, user_field))
                employee[metric] = row['items']
                if metric in {'received', 'issued'}:
                    employee[f'{metric}_orders'] = row['orders']
                if not employee['last_activity'] or row['last_activity'] > employee['last_activity']:
                    employee['last_activity'] = row['last_activity']

        shipped_rows = (
            FulfillmentEvent.objects.filter(
                unit_id__in=unit_queryset.values('pk'),
                to_status=FulfillmentUnitStatusChoices.IN_DELIVERY,
                created_by__isnull=False,
                happened_at__gte=start_at,
                happened_at__lt=end_at,
            )
            .values('created_by_id', 'created_by__first_name', 'created_by__last_name', 'created_by__username')
            .annotate(
                items=Count('unit_id'),
                orders=Count('unit__order_id', distinct=True),
                last_activity=Max('happened_at'),
            )
        )
        for row in shipped_rows:
            user_id = row['created_by_id']
            employee = stats.setdefault(user_id, empty_employee(row, 'created_by'))
            employee['shipped'] = row['items']
            employee['shipped_orders'] = row['orders']
            if not employee['last_activity'] or row['last_activity'] > employee['last_activity']:
                employee['last_activity'] = row['last_activity']

        return sorted(stats.values(), key=lambda row: (-row['issued'], -row['shipped'], -row['received'], row['name']))

    @staticmethod
    def _point_rows(points, unit_queryset, issued_queryset, charge_queryset, start_at, end_at) -> list[dict]:
        """Собирает сравнение выбранных ПВЗ"""

        stats = {
            point.pk: {
                'name': point.name,
                'address': point.address,
                'issued_orders': 0,
                'issued_items': 0,
                'returns': 0,
                'ready': 0,
                'accrued': 0,
            }
            for point in points
        }
        for row in issued_queryset.values('network_pickup_point_id').annotate(
            issued_orders=Count('order_id', distinct=True), issued_items=Count('pk')
        ):
            stats[row['network_pickup_point_id']].update(row)
        for row in (
            unit_queryset.filter(return_received_at__gte=start_at, return_received_at__lt=end_at)
            .values('network_pickup_point_id')
            .annotate(returns=Count('pk'))
        ):
            stats[row['network_pickup_point_id']]['returns'] = row['returns']
        for row in (
            unit_queryset.filter(status='delivered').values('network_pickup_point_id').annotate(ready=Count('pk'))
        ):
            stats[row['network_pickup_point_id']]['ready'] = row['ready']
        for row in charge_queryset.values('pickup_point_id').annotate(accrued=Sum('amount')):
            stats[row['pickup_point_id']]['accrued'] = row['accrued'] or 0

        return list(stats.values())

    def get_context_data(self, **kwargs):
        """Формирует показатели, графики и таблицы owner-only страницы"""

        from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices

        context = super().get_context_data(**kwargs)
        pickup_point_queryset = self.get_pickup_points()
        all_points = list(pickup_point_queryset)
        today = timezone.localdate()
        default_start_date = today - timedelta(days=29)
        filter_form = PickupStatisticsFilterForm(
            self.request.GET or None,
            pickup_points=pickup_point_queryset,
            initial={'start_date': default_start_date, 'end_date': today},
        )
        if filter_form.is_valid():
            start_date = filter_form.cleaned_data['start_date']
            end_date = filter_form.cleaned_data['end_date']
            selected_pickup_point = filter_form.cleaned_data['pickup_point']
        else:
            start_date = default_start_date
            end_date = today
            selected_pickup_point = None
        points = [selected_pickup_point] if selected_pickup_point else all_points
        point_ids = [point.pk for point in points]

        current_timezone = timezone.get_current_timezone()
        start_at = timezone.make_aware(datetime.combine(start_date, time.min), current_timezone)
        end_at = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min), current_timezone)
        period_days = (end_date - start_date).days + 1
        previous_start_at = start_at - timedelta(days=period_days)

        unit_queryset = FulfillmentUnit.objects.filter(
            is_active=True,
            network_pickup_point_id__in=point_ids,
        )
        issued_queryset = unit_queryset.filter(issued_at__gte=start_at, issued_at__lt=end_at)
        previous_issued_queryset = unit_queryset.filter(
            issued_at__gte=previous_start_at,
            issued_at__lt=start_at,
        )
        charge_queryset = PickupServiceCharge.objects.filter(
            pickup_point_id__in=point_ids,
            status=PickupServiceChargeStatusChoices.ACCRUED,
            calculated_at__gte=start_at,
            calculated_at__lt=end_at,
        )
        previous_charge_queryset = PickupServiceCharge.objects.filter(
            pickup_point_id__in=point_ids,
            status=PickupServiceChargeStatusChoices.ACCRUED,
            calculated_at__gte=previous_start_at,
            calculated_at__lt=start_at,
        )

        issued = issued_queryset.aggregate(items=Count('pk'), orders=Count('order_id', distinct=True))
        previous_issued = previous_issued_queryset.aggregate(items=Count('pk'), orders=Count('order_id', distinct=True))
        accrued = charge_queryset.aggregate(total=Sum('amount'))['total'] or 0
        previous_accrued = previous_charge_queryset.aggregate(total=Sum('amount'))['total'] or 0
        returns = unit_queryset.filter(return_received_at__gte=start_at, return_received_at__lt=end_at).count()
        ready = unit_queryset.filter(status=FulfillmentUnitStatusChoices.DELIVERED).count()

        days = [start_date + timedelta(days=offset) for offset in range(period_days)]
        issued_by_day = {
            row['day']: row
            for row in issued_queryset.annotate(day=TruncDate('issued_at', tzinfo=current_timezone))
            .values('day')
            .annotate(items=Count('pk'), orders=Count('order_id', distinct=True))
        }
        charges_by_day = {
            row['day']: row['amount'] or 0
            for row in charge_queryset.annotate(day=TruncDate('calculated_at', tzinfo=current_timezone))
            .values('day')
            .annotate(amount=Sum('amount'))
        }
        labels = [day.strftime('%d.%m') for day in days]
        issued_chart_data = json.dumps(
            {
                'labels': labels,
                'datasets': [
                    {
                        'label': 'Заказы',
                        'data': [issued_by_day.get(day, {}).get('orders', 0) for day in days],
                        'borderColor': 'var(--color-primary-500)',
                    },
                    {
                        'label': 'Товары',
                        'data': [issued_by_day.get(day, {}).get('items', 0) for day in days],
                        'borderColor': 'var(--color-green-500)',
                    },
                ],
            }
        )
        accrued_chart_data = json.dumps(
            {
                'labels': labels,
                'datasets': [
                    {
                        'label': 'Начислено, руб.',
                        'data': [charges_by_day.get(day, 0) for day in days],
                        'backgroundColor': 'var(--color-primary-500)',
                    }
                ],
            }
        )
        chart_options = json.dumps({'responsive': True, 'maintainAspectRatio': False})

        context.update(
            {
                'dashboard_url': reverse('admin:index', current_app=self.model_admin.admin_site.name),
                'filter_form': filter_form,
                'statistics': {
                    'all_points': all_points,
                    'cards': [
                        {
                            'title': 'Выдано заказов',
                            'value': issued['orders'],
                            'delta': _statistics_delta(issued['orders'], previous_issued['orders']),
                        },
                        {
                            'title': 'Выдано товаров',
                            'value': issued['items'],
                            'delta': _statistics_delta(issued['items'], previous_issued['items']),
                        },
                        {
                            'title': 'Начислено ПВЗ',
                            'value': accrued,
                            'suffix': ' руб.',
                            'delta': _statistics_delta(accrued, previous_accrued),
                        },
                        {'title': 'Возвраты клиентов', 'value': returns, 'description': 'Принято за период'},
                        {'title': 'Готовы к выдаче', 'value': ready, 'description': 'Сейчас на выбранных ПВЗ'},
                    ],
                    'issued_chart_data': issued_chart_data,
                    'accrued_chart_data': accrued_chart_data,
                    'chart_options': chart_options,
                    'point_rows': self._point_rows(
                        points, unit_queryset, issued_queryset, charge_queryset, start_at, end_at
                    ),
                    'staff_rows': self._staff_rows(unit_queryset, start_at, end_at),
                },
            }
        )
        return context


@admin.register(PickupPoint)
class PickupPointAdmin(PickupScopedAdminMixin, BaseModelAdmin):
    pickup_point_filter_field = 'pk'
    change_form_before_template = 'admin/pickup/pickuppoint/staff_activity.html'
    actions_list = ['open_map']
    date_hierarchy = 'created_at'
    list_per_page = 50
    list_display = (
        'id',
        'name',
        'city',
        'point_type',
        'owner',
        'address',
        'phone',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        ('owner', AutocompleteSelectMultipleFilter),
        ('city', AutocompleteSelectMultipleFilter),
        ('point_type', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('owner', 'city', 'point_type')
    autocomplete_fields = ('owner', 'city', 'point_type')
    search_fields = ('id', 'name', 'slug', 'address', 'phone', 'owner__username', 'owner__email')
    prepopulated_fields = {'slug': ['name']}
    readonly_fields = ('id', 'pvz_url_display', 'created_at', 'updated_at')
    fieldsets = (
        (
            'ПВЗ',
            {
                'fields': (
                    ('name', 'slug'),
                    ('owner', 'city'),
                    ('point_type', 'phone'),
                    'assembly_minutes',
                    'pickup_price',
                    'address',
                    'location',
                    'comment',
                )
            },
        ),
        (
            'Публичная страница оплаты (для наклейки/QR)',
            {'fields': ('pvz_url_display',)},
        ),
        SYSTEM_FIELDSET,
    )

    @admin.display(description='Ссылка для наклейки/QR')
    def pvz_url_display(self, obj):
        from django.utils.html import format_html

        if not obj:
            return '—'

        url = f'https://{settings.DOMAIN}/pvz/{obj.pk}/'
        return format_html('<a href="{url}" target="_blank" rel="noopener">{url}</a>', url=url)

    inlines = (
        PickupPointWorkingHoursInline,
        PickupPointMembershipInline,
        PickupPointSellerContractInline,
        WarehouseDeliveryScheduleInline,
    )

    @staticmethod
    def _staff_activity_row(user, role, now, request):
        last_activity = user.last_activity
        user_admin = admin.site._registry.get(type(user))
        return {
            'name': user.get_full_name() or user.username,
            'url': reverse('admin:core_user_change', args=[user.pk])
            if request and user_admin and user_admin.has_view_or_change_permission(request, user)
            else None,
            'role': role,
            'last_activity': last_activity,
            'is_online': bool(last_activity and last_activity >= now - timedelta(minutes=10)),
        }

    def get_staff_activity(self, pickup_point, request=None):
        """Собирает сотрудников ПВЗ, проявлявших активность сегодня"""

        now = timezone.now()
        local_now = timezone.localtime(now)
        today_started_at = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        memberships = list(
            pickup_point.memberships.filter(
                status=PickupPointMembershipStatusChoices.ACTIVE,
                is_active=True,
                user__is_active=True,
            )
            .exclude(user_id=pickup_point.owner_id)
            .select_related('user')
            .order_by('-user__last_activity')
        )
        rows = [
            self._staff_activity_row(membership.user, membership.get_role_display(), now, request)
            for membership in memberships
            if membership.user.last_activity and membership.user.last_activity >= today_started_at
        ]
        owner = pickup_point.owner
        owner_row = None
        if owner.is_active and owner.last_activity and owner.last_activity >= today_started_at:
            owner_row = self._staff_activity_row(owner, 'Владелец', now, request)

        return {
            'rows': rows,
            'online_count': sum(row['is_online'] for row in rows),
            'absent_count': len(memberships) - len(rows),
            'owner': owner_row,
            'updated_at': now,
        }

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        extra_context = extra_context or {}
        pickup_point = self.get_object(request, object_id) if object_id else None
        extra_context['staff_activity'] = self.get_staff_activity(pickup_point, request) if pickup_point else None
        return super().changeform_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        map_view = self.admin_site.admin_view(PickupPointMapView.as_view(model_admin=self))
        slide_generator_view = self.admin_site.admin_view(PickupPointSlideGeneratorView.as_view(model_admin=self))
        statistics_view = self.admin_site.admin_view(PickupPointStatisticsView.as_view(model_admin=self))
        custom_urls = [
            path(
                'select-current/',
                self.admin_site.admin_view(self.select_current),
                name='pickup_pickuppoint_select_current',
            ),
            path('map/', map_view, name='pickup_pickuppoint_map'),
            path(
                'city-autocomplete/',
                self.admin_site.admin_view(PickupCityAutocompleteView.as_view()),
                name='pickup_pickuppoint_city_autocomplete',
            ),
            path('generate-slide/', slide_generator_view, name='pickup_pickuppoint_generate_slide'),
            path('statistics/', statistics_view, name='pickup_pickuppoint_statistics'),
        ]
        return custom_urls + urls

    def select_current(self, request):
        """Сохраняет выбранный пользователем ПВЗ в сессии"""

        from pickup.forms import CurrentPickupPointForm

        form = CurrentPickupPointForm(request, request.POST or None)
        if request.method == 'POST' and form.is_valid():
            request.session[CURRENT_PICKUP_POINT_SESSION_KEY] = form.cleaned_data['pickup_point'].pk
        elif request.method == 'POST':
            get_current_pickup_point(request)
            self.message_user(request, 'Выбранный ПВЗ недоступен', level=messages.ERROR)

        next_url = request.POST.get('next') or reverse('admin:index')
        if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            next_url = reverse('admin:index')
        return redirect(next_url)

    @action(
        description='Карта ПВЗ',
        url_path='open-map',
        icon='map',
        variant=ActionVariant.PRIMARY,
        permissions=['pickup_map'],
    )
    def open_map(self, request):
        return redirect(reverse('admin:pickup_pickuppoint_map', current_app=self.admin_site.name))

    def has_pickup_map_permission(self, request):
        return request.user.is_superuser


@admin.register(PickupPointType)
class PickupPointTypeAdmin(BaseModelAdmin):
    list_display = ('id', 'code', 'name', 'pickup_points_count', 'is_active', 'created_at')
    list_display_links = ('name',)
    search_fields = ('code', 'name')
    list_filter = ('is_active',)
    readonly_fields = ('id', 'created_at', 'updated_at')
    date_hierarchy = 'created_at'
    fieldsets = (('Тип ПВЗ', {'fields': (('code', 'name'),)}), SYSTEM_FIELDSET)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(pickup_points_count=Count('pickup_points'))

    @display(description='ПВЗ')
    def pickup_points_count(self, obj):
        return getattr(obj, 'pickup_points_count', 0)


@admin.register(PickupPointMembership)
class PickupPointMembershipAdmin(PickupScopedAdminMixin, BaseModelAdmin):
    view_permission = PickupPointPermission.STAFF_VIEW
    change_permission = PickupPointPermission.STAFF_MANAGE
    date_hierarchy = 'created_at'
    list_display = ('id', 'pickup_point', 'user', 'role', 'status', 'is_active', 'accepted_at', 'last_used_at')
    list_display_links = ('id',)
    list_filter = (
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('user', AutocompleteSelectMultipleFilter),
        'role',
        'status',
        'is_active',
    )
    list_select_related = ('pickup_point', 'user', 'invited_by')
    autocomplete_fields = ('pickup_point', 'user', 'invited_by')
    search_fields = (
        'id',
        'pickup_point__name',
        'pickup_point__address',
        'user__username',
        'user__email',
        'user__phone',
    )
    readonly_fields = ('id', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Сотрудник ПВЗ',
            {
                'fields': (
                    ('pickup_point', 'user'),
                    ('role', 'status'),
                    'extra_permissions',
                    'denied_permissions',
                    ('invited_by', 'accepted_at'),
                ),
            },
        ),
        SYSTEM_FIELDSET,
    )


@admin.register(PickupPointSellerContract)
class PickupPointSellerContractAdmin(PickupScopedAdminMixin, BaseModelAdmin):
    view_permission = PickupPointPermission.FINANCE_VIEW
    change_permission = PickupPointPermission.FINANCE_VIEW
    date_hierarchy = 'created_at'
    list_per_page = 50
    list_display = (
        'id',
        'pickup_point',
        'seller',
        'status',
        'starts_at',
        'ends_at',
        'is_active',
    )
    list_display_links = ('id',)
    list_filter = (
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('status', ChoicesDropdownFilter),
        ('issue_fee_calculation', ChoicesDropdownFilter),
        'is_active',
    )
    list_select_related = ('pickup_point', 'seller')
    autocomplete_fields = ('pickup_point', 'seller')
    search_fields = ('id', 'pickup_point__name', 'pickup_point__address', 'seller__name', 'comment')
    readonly_fields = ('id', 'created_at', 'updated_at')
    conditional_fields = {
        'min_amount': "issue_fee_calculation == 'order_percent' || issue_fee_calculation == 'profit_percent'",
        'max_amount': "issue_fee_calculation == 'order_percent' || issue_fee_calculation == 'profit_percent'",
    }
    fieldsets = (
        (
            'Договор',
            {
                'fields': (
                    ('pickup_point', 'seller'),
                    ('status', 'issue_fee_calculation'),
                    ('min_amount', 'max_amount'),
                    ('issue_fee_value', 'return_fee_value'),
                ),
            },
        ),
        ('Сроки', {'fields': (('starts_at', 'ends_at'),)}),
        ('Дополнительно', {'fields': ('comment',)}),
        SYSTEM_FIELDSET,
    )


@admin.register(PickupServiceCharge)
class PickupServiceChargeAdmin(PickupScopedAdminMixin, BaseModelAdmin, ImportExportMixin):
    actions_list = ['open_statistics']
    view_permission = PickupPointPermission.FINANCE_VIEW
    change_permission = PickupPointPermission.FINANCE_VIEW
    date_hierarchy = 'created_at'
    list_per_page = 50
    list_display = (
        'id',
        'order',
        'pickup_point',
        'seller',
        'charge_type',
        'status',
        'calculation',
        'basis_amount_snapshot',
        'amount',
        'calculated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('charge_type', ChoicesDropdownFilter),
        ('status', ChoicesDropdownFilter),
        ('calculation', ChoicesDropdownFilter),
        ('amount', RangeNumericFilter),
        ('calculated_at', RangeDateTimeFilter),
    )
    list_select_related = (
        'order',
        'order__city',
        'order__customer',
        'contract',
        'pickup_point',
        'seller',
        'created_by',
    )
    autocomplete_fields = ('order', 'contract', 'pickup_point', 'seller', 'created_by')
    autocomplete_depends_on = {
        'contract': 'pickup_point',
    }
    search_fields = ('id', 'order__number', 'pickup_point__name', 'seller__name')
    readonly_fields = ('id', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Начисление',
            {
                'fields': (
                    ('order', 'contract'),
                    ('pickup_point', 'seller'),
                    ('charge_type', 'status'),
                    'calculation',
                    ('fee_value_snapshot', 'basis_amount_snapshot'),
                    ('created_by', 'calculated_at'),
                    'amount',
                ),
            },
        ),
        ('Служебное', {'fields': (('id', 'created_at', 'updated_at'),)}),
    )

    def get_urls(self):
        view = self.admin_site.admin_view(PickupChargeStatisticsView.as_view(model_admin=self))
        return [path('statistics/', view, name='pickup_pickupservicecharge_statistics'), *super().get_urls()]

    @action(description='Статистика начислений', icon='analytics', permissions=['charge_statistics'])
    def open_statistics(self, request):
        return redirect(reverse('admin:pickup_pickupservicecharge_statistics', current_app=self.admin_site.name))

    def has_charge_statistics_permission(self, request):
        return request.user.is_superuser or PickupPoint.objects.filter(owner=request.user).exists()


@admin.register(PickupIssueSession)
class PickupIssueSessionAdmin(PickupScopedAdminMixin, BaseModelAdmin):
    """Сеансы выдачи ПВЗ (просмотр и контроль; правится через рабочее место выдачи)."""

    allow_object_change = False
    view_permission = PickupPointPermission.ORDERS_VIEW

    date_hierarchy = 'created_at'
    list_per_page = 50
    list_display = (
        'id',
        'pickup_point',
        'order',
        'status',
        'amount',
        'manager',
        'created_at',
        'completed_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('order', AutocompleteSelectMultipleFilter),
        ('manager', AutocompleteSelectMultipleFilter),
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('status', ChoicesDropdownFilter),
        ('amount', RangeNumericFilter),
        ('created_at', RangeDateTimeFilter),
    )
    list_select_related = ('pickup_point', 'order', 'order__city', 'order__customer', 'manager', 'payment')
    autocomplete_fields = ('pickup_point', 'order', 'manager', 'payment')
    search_fields = ('id', 'order__number', 'pickup_point__name')
    readonly_fields = ('id', 'taken_units', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Сеанс выдачи',
            {
                'fields': (
                    ('pickup_point', 'order'),
                    ('status', 'amount'),
                    ('manager', 'payment'),
                    ('expires_at', 'completed_at'),
                    'taken_units',
                ),
            },
        ),
        # У сеанса нет is_active, поэтому свой служебный блок (не SYSTEM_FIELDSET)
        ('Служебное', {'fields': (('id', 'created_at', 'updated_at'),)}),
    )

    def has_add_permission(self, request):
        return False
