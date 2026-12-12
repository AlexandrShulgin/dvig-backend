from datetime import time

from django import forms
from django.db import transaction
from django.urls import path
from django.forms import BaseModelFormSet, BaseInlineFormSet
from django.contrib import admin, messages
from django.db.models import Q
from django.shortcuts import redirect
from django.core.exceptions import ValidationError, PermissionDenied

from geo.models import City
from common.admin import BaseModelAdmin, SYSTEM_FIELDSET
from pickup.models import PickupPoint
from seller.models import (
    Store,
    Seller,
    SellerTag,
    Warehouse,
    SellerBranch,
    SellerFollow,
    SellerInvite,
    SellerReview,
    SellerMembership,
    StoreWorkingHours,
    WarehouseStoreRoute,
    WarehouseWorkingHours,
    WarehouseDeliverySchedule,
)
from common.choices import WeekdayChoices
from seller.widgets import rating_stars, StarRatingWidget
from seller.admin_inlines import SellerImageInline, SellerReviewInline, SellerMembershipInline, SellerReviewImageInline

from unfold.admin import TabularInline
from unfold.contrib.filters.admin import DropdownFilter, AutocompleteSelectMultipleFilter


@admin.register(Seller)
class SellerAdmin(BaseModelAdmin):
    conditional_fields = dict.fromkeys(
        ('legal_address', 'kpp', 'ogrn', 'taxation_system', 'vat'), "type != 'individual'"
    )
    inlines = (SellerMembershipInline, SellerImageInline, SellerReviewInline)
    list_display = (
        'id',
        'owner',
        'name',
        'phone',
        'email',
        'type',
        'inn',
        'kpp',
        'ogrn',
        'taxation_system',
        'vat',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    list_filter = (('owner', AutocompleteSelectMultipleFilter), 'type', 'taxation_system', 'vat', 'is_active')
    list_select_related = ('owner',)
    autocomplete_fields = list_select_related
    filter_horizontal = ('tags',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'phone', 'email', 'legal_address', 'inn', 'kpp', 'ogrn')
    prepopulated_fields = {'slug': ['name']}

    readonly_fields = ('id', 'created_at', 'updated_at')

    fieldsets = (
        (
            'Основное',
            {
                'fields': (
                    'owner',
                    ('name', 'slug'),
                    'logo',
                    'description',
                    'tags',
                ),
            },
        ),
        ('Контакты', {'fields': (('phone', 'email'),)}),
        (
            'Услуги доставки за заказ',
            {
                'fields': (
                    ('cdek_packaging_price', 'cdek_terminal_delivery_price'),
                    ('dellin_packaging_price', 'dellin_terminal_delivery_price'),
                ),
                'description': 'Оплачиваются вместе с товаром. Тариф перевозчика покупатель оплачивает при получении.',
            },
        ),
        (
            'Юридические данные',
            {
                'fields': (
                    'type',
                    'legal_address',
                    ('inn', 'kpp'),
                    'ogrn',
                    ('taxation_system', 'vat'),
                ),
            },
        ),
        SYSTEM_FIELDSET,
    )


@admin.register(SellerTag)
class SellerTagAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'slug', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    list_filter = ('is_active',)
    search_fields = ('id', 'name', 'slug')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(SellerMembership)
class SellerMembershipAdmin(BaseModelAdmin):
    list_display = ('id', 'seller', 'user', 'role', 'status', 'is_active', 'accepted_at', 'last_used_at')
    list_display_links = ('id',)

    list_filter = (
        ('seller', AutocompleteSelectMultipleFilter),
        ('user', AutocompleteSelectMultipleFilter),
        'role',
        'status',
        'is_active',
    )
    list_select_related = ('seller', 'user', 'invited_by')
    autocomplete_fields = ('seller', 'user', 'invited_by')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'seller__name', 'user__username', 'user__email', 'user__phone')


@admin.register(SellerFollow)
class SellerFollowAdmin(BaseModelAdmin):
    list_display = ('id', 'seller', 'user', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('seller', AutocompleteSelectMultipleFilter),
        ('user', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('seller', 'user')
    autocomplete_fields = ('seller', 'user')
    date_hierarchy = 'created_at'
    search_fields = ('id', 'seller__name', 'user__username', 'user__email', 'user__phone')


@admin.register(SellerReview)
class SellerReviewAdmin(BaseModelAdmin):
    inlines = (SellerReviewImageInline,)
    list_display = ('id', 'order', 'show_rating', 'source', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('order__customer', AutocompleteSelectMultipleFilter),
        ('order__seller', AutocompleteSelectMultipleFilter),
        'rating',
        'source',
        'is_active',
    )
    list_select_related = ('order', 'order__seller', 'order__customer', 'order__city')
    autocomplete_fields = ('order',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'order__number', 'order__seller__name', 'order__customer__username')

    @admin.display(description='Оценка', ordering='rating')
    def show_rating(self, obj):
        return rating_stars(obj.rating)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'rating':
            kwargs['widget'] = StarRatingWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(SellerInvite)
class SellerInviteAdmin(BaseModelAdmin):
    list_display = ('id', 'seller', 'email', 'role', 'invited_by', 'expires_at', 'accepted_at', 'is_active')
    list_display_links = ('id',)

    list_filter = (
        ('seller', AutocompleteSelectMultipleFilter),
        ('invited_by', AutocompleteSelectMultipleFilter),
        ('accepted_by', AutocompleteSelectMultipleFilter),
        'role',
        'is_active',
    )
    list_select_related = ('seller', 'invited_by', 'accepted_by')
    autocomplete_fields = ('seller', 'invited_by', 'accepted_by')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'seller__name', 'email', 'token_hash')


@admin.register(SellerBranch)
class SellerBranchAdmin(BaseModelAdmin):
    list_display = ('id', 'seller', 'city', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('city',)

    list_filter = (
        ('seller__owner', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('city', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('seller', 'seller__owner', 'city')
    autocomplete_fields = ('seller', 'city')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'seller__name', 'city__name')

    # TODO: Добавить fieldsets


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


class WarehouseWorkingHoursInline(TabularInline):
    extra = 0
    model = WarehouseWorkingHours
    formset = UniqueWeekdayInlineFormSet
    fields = ('weekday', 'opens_at', 'closes_at', 'is_closed')


@admin.register(Warehouse)
class WarehouseAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'name',
        'organization_name',
        'organization_inn',
        'seller_branch',
        'city',
        'warehouse_type',
        'supplier_code',
        'address',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)

    list_filter = (
        ('seller_branch__seller__owner', AutocompleteSelectMultipleFilter),
        ('seller_branch__seller', AutocompleteSelectMultipleFilter),
        ('seller_branch', AutocompleteSelectMultipleFilter),
        ('seller_branch__city', AutocompleteSelectMultipleFilter),
        ('city', AutocompleteSelectMultipleFilter),
        'warehouse_type',
        'supplier_code',
        'is_active',
    )
    list_select_related = (
        'seller_branch',
        'seller_branch__seller',
        'seller_branch__seller__owner',
        'seller_branch__city',
        'city',
    )
    autocomplete_fields = ('seller_branch', 'city')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'address')

    inlines = (WarehouseWorkingHoursInline,)

    fieldsets = (
        (
            'Основное',
            {
                'fields': (
                    'name',
                    ('organization_name', 'organization_inn'),
                    'warehouse_type',
                    'supplier_code',
                    'seller_branch',
                    'city',
                    'address',
                    'location',
                    'preparation_minutes',
                    'calendar_exceptions',
                    'is_active',
                ),
            },
        ),
    )

    def get_search_results(self, request, queryset, search_term):
        """При фильтрации по продавцу показываем и виртуальные склады"""

        import json

        from django.db.models import F

        from seller.models import WarehouseTypeChoices

        try:
            forward_data = json.loads(request.GET.get('forward') or '{}')
        except json.JSONDecodeError:
            forward_data = {}
        if not isinstance(forward_data, dict):
            forward_data = {}

        product_id = forward_data.get('stock_items__product')
        if product_id:
            queryset = queryset.filter(
                stock_items__product_id=product_id,
                stock_items__is_active=True,
                stock_items__qty__gt=F('stock_items__reserved_qty'),
            )

        seller_id = request.GET.get('seller_branch__seller_id') or forward_data.pop('seller_branch__seller', None)
        if seller_id:
            mutable = request.GET.copy()
            mutable.pop('seller_branch__seller_id', None)
            if forward_data:
                mutable['forward'] = json.dumps(forward_data)
            else:
                mutable.pop('forward', None)
            request.GET = mutable
            queryset = queryset.filter(
                Q(seller_branch__seller_id=seller_id) | Q(warehouse_type=WarehouseTypeChoices.VIRTUAL)
            )

        return super().get_search_results(request, queryset, search_term)


class StoreWorkingHoursInline(TabularInline):
    extra = 0
    model = StoreWorkingHours
    formset = UniqueWeekdayInlineFormSet
    fields = ('weekday', 'opens_at', 'closes_at', 'is_closed')


@admin.register(Store)
class StoreAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'seller_branch', 'warehouse', 'address', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)

    list_filter = (
        ('seller_branch__seller__owner', AutocompleteSelectMultipleFilter),
        ('seller_branch__seller', AutocompleteSelectMultipleFilter),
        ('seller_branch', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('seller_branch__city', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = (
        'seller_branch',
        'seller_branch__seller',
        'seller_branch__seller__owner',
        'seller_branch__city',
        'warehouse',
    )
    autocomplete_fields = ('seller_branch', 'warehouse')
    autocomplete_depends_on = {
        'warehouse': 'seller_branch',
    }

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'address')

    inlines = (StoreWorkingHoursInline,)


@admin.register(WarehouseStoreRoute)
class WarehouseStoreRouteAdmin(BaseModelAdmin):
    list_display = ('id', 'warehouse', 'store', 'transit_minutes', 'is_active')
    list_display_links = ('id',)

    list_filter = (
        ('warehouse__seller_branch__seller', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('store', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = (
        'warehouse',
        'warehouse__seller_branch',
        'warehouse__seller_branch__seller',
        'store',
        'store__seller_branch',
        'store__seller_branch__seller',
    )
    autocomplete_fields = ('warehouse', 'store')
    autocomplete_depends_on = {
        'store': 'warehouse',
    }

    search_fields = ('id', 'warehouse__address', 'store__address')


@admin.register(WarehouseWorkingHours)
class WarehouseWorkingHoursAdmin(BaseModelAdmin):
    list_display = ('id', 'warehouse', 'weekday', 'opens_at', 'closes_at', 'is_closed')
    list_display_links = ('id',)

    list_filter = (
        ('warehouse__seller_branch__seller', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        'weekday',
        'is_closed',
    )
    list_select_related = ('warehouse', 'warehouse__seller_branch', 'warehouse__seller_branch__seller')
    autocomplete_fields = ('warehouse',)


@admin.register(StoreWorkingHours)
class StoreWorkingHoursAdmin(BaseModelAdmin):
    list_display = ('id', 'store', 'weekday', 'opens_at', 'closes_at', 'is_closed')
    list_display_links = ('id',)

    list_filter = (
        ('store__seller_branch__seller', AutocompleteSelectMultipleFilter),
        ('store', AutocompleteSelectMultipleFilter),
        'weekday',
        'is_closed',
    )
    list_select_related = ('store', 'store__seller_branch', 'store__seller_branch__seller')
    autocomplete_fields = ('store',)


class CopyDeliverySchedulesForm(forms.Form):
    warehouses = forms.ModelMultipleChoiceField(
        label='Склады',
        queryset=Warehouse.objects.filter(is_active=True).select_related(
            'seller_branch__seller', 'seller_branch__city'
        ),
        widget=admin.widgets.FilteredSelectMultiple('Склады', False),
    )
    pickup_points = forms.ModelMultipleChoiceField(
        label='Сетевые ПВЗ',
        queryset=PickupPoint.objects.filter(is_active=True),
        widget=admin.widgets.FilteredSelectMultiple('Сетевые ПВЗ', False),
    )


class CreateDeliverySchedulesForm(CopyDeliverySchedulesForm):
    weekdays = forms.MultipleChoiceField(
        label='Дни недели',
        choices=WeekdayChoices.choices,
        initial=[str(day.value) for day in WeekdayChoices],
        widget=forms.CheckboxSelectMultiple,
    )
    delivery_window_start = forms.TimeField(label='Начало окна доставки', initial=time(10))
    delivery_window_end = forms.TimeField(label='Конец окна доставки', initial=time(18))
    order_cutoff_time = forms.TimeField(label='Дедлайн заказа', initial=time(16))

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('delivery_window_start'), cleaned.get('delivery_window_end')
        if start and end and start >= end:
            self.add_error('delivery_window_end', 'Конец окна доставки должен быть позже начала')
        return cleaned


class ScheduleWarehouseCityFilter(DropdownFilter):
    title = 'Город склада'
    parameter_name = 'warehouse_city'

    def lookups(self, request, model_admin):
        schedules = model_admin.get_queryset(request)
        city_ids = schedules.values('warehouse__city_id')
        cities = City.objects.filter(pk__in=city_ids).select_related('region').order_by('name')
        return [(city.pk, str(city)) for city in cities]

    def queryset(self, request, queryset):
        if self.value() and self.value().isdigit():
            return queryset.filter(warehouse__city_id=self.value())
        return queryset


class SchedulePickupCityFilter(AutocompleteSelectMultipleFilter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.title = 'Город ПВЗ'


class ScheduleChangelistFormSet(BaseModelFormSet):
    def clean(self):
        super().clean()
        seen = set()
        for form in self.forms:
            if form.errors or not form.instance.pk:
                continue
            instance = form.instance
            key = (
                instance.warehouse_id,
                instance.pickup_point_id,
                form.cleaned_data['weekday'],
                form.cleaned_data['delivery_window_start'],
            )
            if key in seen:
                form.add_error(None, 'В списке есть графики с одинаковым днём и началом окна для одного склада и ПВЗ.')
                continue
            seen.add(key)
            if not form.has_changed():
                continue
            if (
                WarehouseDeliverySchedule.objects.filter(
                    warehouse_id=instance.warehouse_id,
                    pickup_point_id=instance.pickup_point_id,
                    weekday=form.cleaned_data['weekday'],
                    delivery_window_start=form.cleaned_data['delivery_window_start'],
                )
                .exclude(pk=instance.pk)
                .exists()
            ):
                form.add_error(None, 'Для этого склада и ПВЗ уже есть график с таким днём и началом окна.')


@admin.register(WarehouseDeliverySchedule)
class WarehouseDeliveryScheduleAdmin(BaseModelAdmin):
    actions = ('copy_schedules',)
    list_display = (
        'id',
        'warehouse',
        'pickup_point',
        'weekday',
        'delivery_window_start',
        'delivery_window_end',
        'order_cutoff_time',
        'order_cutoff_day_offset',
        'supports_urgent',
        'is_active',
    )
    list_display_links = ('id',)
    list_editable = (
        'weekday',
        'delivery_window_start',
        'delivery_window_end',
        'order_cutoff_time',
        'order_cutoff_day_offset',
    )

    def get_changelist_formset(self, request, **kwargs):
        kwargs['formset'] = ScheduleChangelistFormSet
        return super().get_changelist_formset(request, **kwargs)

    list_filter = (
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('pickup_point', AutocompleteSelectMultipleFilter),
        ('pickup_point__city', SchedulePickupCityFilter),
        ScheduleWarehouseCityFilter,
        'weekday',
        'supports_urgent',
        'is_active',
    )
    list_select_related = ('warehouse', 'warehouse__seller_branch', 'pickup_point')
    autocomplete_fields = ('warehouse', 'pickup_point')

    search_fields = ('id', 'warehouse__name', 'pickup_point__name')

    def get_urls(self):
        return [
            path(
                'create-many/',
                self.admin_site.admin_view(self.create_many),
                name='seller_delivery_schedule_create_many',
            ),
            *super().get_urls(),
        ]

    def create_many(self, request):
        if not request.user.is_superuser or not self.has_add_permission(request):
            raise PermissionDenied
        initial = {}
        point_id = request.GET.get('pickup_point')
        if point_id and point_id.isdecimal() and PickupPoint.objects.filter(pk=point_id, is_active=True).exists():
            initial['pickup_points'] = [point_id]
        form = CreateDeliverySchedulesForm(request.POST if request.method == 'POST' else None, initial=initial)
        if request.method == 'POST' and form.is_valid():
            warehouses = list(form.cleaned_data['warehouses'])
            points = list(form.cleaned_data['pickup_points'])
            weekdays = [int(day) for day in form.cleaned_data['weekdays']]
            with transaction.atomic():
                existing = set(
                    WarehouseDeliverySchedule.objects.filter(
                        warehouse__in=warehouses,
                        pickup_point__in=points,
                        weekday__in=weekdays,
                    ).values_list('warehouse_id', 'pickup_point_id', 'weekday')
                )
                schedules = [
                    WarehouseDeliverySchedule(
                        warehouse=warehouse,
                        pickup_point=point,
                        weekday=day,
                        delivery_window_start=form.cleaned_data['delivery_window_start'],
                        delivery_window_end=form.cleaned_data['delivery_window_end'],
                        order_cutoff_time=form.cleaned_data['order_cutoff_time'],
                    )
                    for warehouse in warehouses
                    for point in points
                    for day in weekdays
                    if (warehouse.pk, point.pk, day) not in existing
                ]
                WarehouseDeliverySchedule.objects.bulk_create(schedules, ignore_conflicts=True, batch_size=1000)
            self.message_user(request, f'Недостающие графики добавлены. Уже было заполнено дней: {len(existing)}.')
            return redirect('admin:seller_warehousedeliveryschedule_changelist')
        return self.render_admin_page(
            request,
            'admin/seller/create_delivery_schedules.html',
            {
                'title': 'Массовое создание графиков доставки',
                'form': form,
                'media': self.media + form.media,
            },
        )

    @admin.action(description='Скопировать графики на склады и в ПВЗ')
    def copy_schedules(self, request, queryset):
        if not request.user.is_superuser or not self.has_add_permission(request):
            raise PermissionDenied
        schedules = list(queryset)
        keys = [(item.weekday, item.delivery_window_start) for item in schedules]
        if len(keys) != len(set(keys)):
            self.message_user(request, 'Выберите только один график для каждого дня и начала окна.', messages.ERROR)
            return None
        form = CopyDeliverySchedulesForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            created = 0
            with transaction.atomic():
                for warehouse in form.cleaned_data['warehouses']:
                    for point in form.cleaned_data['pickup_points']:
                        for item in schedules:
                            _, was_created = WarehouseDeliverySchedule.objects.get_or_create(
                                warehouse=warehouse,
                                pickup_point=point,
                                weekday=item.weekday,
                                delivery_window_start=item.delivery_window_start,
                                defaults={
                                    'delivery_window_end': item.delivery_window_end,
                                    'order_cutoff_time': item.order_cutoff_time,
                                    'order_cutoff_day_offset': item.order_cutoff_day_offset,
                                    'supports_urgent': item.supports_urgent,
                                    'urgent_cutoff_time': item.urgent_cutoff_time,
                                    'urgent_delivery_minutes': item.urgent_delivery_minutes,
                                    'is_active': item.is_active,
                                },
                            )
                            created += was_created
            total = len(schedules) * len(form.cleaned_data['warehouses']) * len(form.cleaned_data['pickup_points'])
            self.message_user(request, f'Создано графиков: {created}. Уже существовали: {total - created}.')
            return redirect('admin:seller_warehousedeliveryschedule_changelist')
        return self.render_admin_page(
            request,
            'admin/seller/copy_delivery_schedules.html',
            {
                'title': 'Копирование графиков доставки',
                'form': form,
                'schedules': schedules,
                'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
                'media': self.media + form.media,
            },
        )

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.is_superuser:
            actions.pop('copy_schedules', None)
        return actions

    conditional_fields = {
        'urgent_cutoff_time': 'supports_urgent',
        'urgent_delivery_minutes': 'supports_urgent',
    }

    fieldsets = (
        (
            'Основное',
            {
                'fields': (
                    'warehouse',
                    'pickup_point',
                    'weekday',
                    'is_active',
                ),
            },
        ),
        (
            'Окно доставки',
            {
                'fields': (
                    'delivery_window_start',
                    'delivery_window_end',
                ),
            },
        ),
        (
            'Дедлайн заказа',
            {
                'fields': (
                    'order_cutoff_time',
                    'order_cutoff_day_offset',
                ),
            },
        ),
        (
            'Срочная доставка',
            {
                'fields': (
                    'supports_urgent',
                    'urgent_cutoff_time',
                    'urgent_delivery_minutes',
                ),
            },
        ),
    )
