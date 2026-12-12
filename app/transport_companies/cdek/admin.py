"""Unfold-админка CDEK-интеграции.

Разделы:
- «Страны CDEK» и «Регионы CDEK» — справочники и связи с нашей географией;
- «Города CDEK» — маппинг geo.City → CDEK city_code;
- «ПВЗ CDEK» — пункты выдачи заказов.
"""

from django.urls import reverse
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.core.exceptions import PermissionDenied

from common.admin import BaseModelAdmin, ReadOnlyModelAdmin, EditableIntegrationFieldsMixin
from common.widgets import YandexPointWidget

from .models import CDEKCity, CDEKRegion, CDEKCountry, CDEKPickupPoint

from unfold.enums import ActionVariant
from unfold.decorators import action, display
from unfold.contrib.filters.admin import ChoicesDropdownFilter, AutocompleteSelectMultipleFilter


@admin.register(CDEKCountry)
class CDEKCountryAdmin(EditableIntegrationFieldsMixin, BaseModelAdmin):
    """Страны CDEK и их связи с нашим справочником"""

    list_display = ('code', 'name', 'country', 'last_seen_at', 'is_active')
    list_editable = ('country',)
    list_select_related = ('country',)
    list_filter = ('is_active',)
    search_fields = ('code', 'name', 'country__name')
    autocomplete_fields = ('country',)
    fieldsets = (
        ('Страна CDEK', {'fields': (('code', 'name'),)}),
        ('Связь с нашей базой', {'fields': (('country', 'is_active'),)}),
        ('Синхронизация', {'classes': ('collapse',), 'fields': ('last_seen_at', 'raw_data')}),
    )


@admin.register(CDEKRegion)
class CDEKRegionAdmin(EditableIntegrationFieldsMixin, BaseModelAdmin):
    """Регионы CDEK и их связи с нашим справочником"""

    list_display = ('cdek_code', 'name', 'country', 'region', 'last_seen_at', 'is_active')
    list_editable = ('region',)
    list_select_related = ('country', 'region')
    list_filter = ('country__code', 'is_active')
    search_fields = ('name', 'cdek_code', 'kladr_region_code', 'region__name')
    autocomplete_fields = ('region',)
    fieldsets = (
        ('Регион CDEK', {'fields': (('cdek_code', 'name'), ('country', 'kladr_region_code'))}),
        ('Связь с нашей базой', {'fields': (('region', 'is_active'),)}),
        ('Синхронизация', {'classes': ('collapse',), 'fields': ('last_seen_at', 'raw_data')}),
    )


@admin.register(CDEKCity)
class CDEKCityAdmin(EditableIntegrationFieldsMixin, BaseModelAdmin):
    """Маппинг наших городов на коды CDEK."""

    actions_list = ('sync_all',)
    actions_detail = ('sync_pickup_points',)
    list_display = (
        'cdek_code',
        'cdek_name',
        'region',
        'fias_guid',
        'city',
        'last_seen_at',
        'is_active',
    )
    list_editable = ('city',)
    list_select_related = ('city', 'city__region', 'region', 'region__country')
    list_filter = ('region__country__code', 'is_active')
    search_fields = ('cdek_name', 'region__name', 'region__country__name', 'cdek_code', 'fias_guid')
    ordering = ('cdek_name',)
    autocomplete_fields = ('city',)
    fieldsets = (
        (
            'Город CDEK',
            {
                'fields': (
                    ('cdek_code', 'cdek_uuid'),
                    ('cdek_name', 'region'),
                    'cdek_sub_region',
                )
            },
        ),
        ('Координаты и доставка', {'fields': ('location', ('time_zone', 'payment_limit'))}),
        (
            'Связь с нашей базой',
            {'fields': (('city', 'fias_guid'), 'is_active')},
        ),
        ('Синхронизация', {'classes': ('collapse',), 'fields': ('last_seen_at', 'raw_data')}),
    )

    def has_sync_permission(self, request, obj=None):
        return request.user.is_superuser

    @action(description='Обновить все данные CDEK', icon='sync', variant=ActionVariant.PRIMARY, permissions=('sync',))
    def sync_all(self, request):
        """Ставит полную синхронизацию CDEK в очередь"""
        if not request.user.is_superuser:
            raise PermissionDenied

        from transport_companies.cdek.tasks import sync_cdek_reference_data_task

        sync_cdek_reference_data_task.delay()
        self.message_user(request, 'Синхронизация CDEK поставлена в очередь', level=messages.SUCCESS)
        return redirect(reverse('admin:cdek_cdekcity_changelist'))

    @action(
        description='Обновить ПВЗ города',
        icon='sync',
        variant=ActionVariant.PRIMARY,
        permissions=('sync',),
    )
    def sync_pickup_points(self, request, object_id: int):
        """Ставит синхронизацию ПВЗ выбранного города в очередь"""
        if not request.user.is_superuser:
            raise PermissionDenied

        from transport_companies.cdek.tasks import sync_cdek_city_pickup_points_task

        city = self.get_object(request, object_id)
        if city is None:
            return redirect(reverse('admin:cdek_cdekcity_changelist'))

        sync_cdek_city_pickup_points_task.delay(city.cdek_code)
        self.message_user(request, f'Синхронизация ПВЗ для {city.cdek_name} поставлена в очередь')
        return redirect(reverse('admin:cdek_cdekcity_change', args=(city.pk,)))


@admin.register(CDEKPickupPoint)
class CDEKPickupPointAdmin(ReadOnlyModelAdmin):
    """Пункты выдачи CDEK."""

    list_per_page = 50
    list_display = (
        'code',
        'pvz_type',
        'display_city',
        'address',
        'work_time',
        'last_seen_at',
        'is_handout',
        'is_reception',
        'have_cashless',
        'have_cash',
        'is_active',
    )
    list_display_links = ('code', 'address')
    list_select_related = ('cdek_city', 'cdek_city__region')
    list_filter = (
        ('cdek_city', AutocompleteSelectMultipleFilter),
        ('pvz_type', ChoicesDropdownFilter),
        'is_handout',
        'is_reception',
        'have_cashless',
        'have_cash',
        'is_active',
    )
    search_fields = ('code', 'name', 'address', 'postal_code', 'phone', 'cdek_city__cdek_name')
    ordering = ('cdek_city__cdek_name', 'address')
    readonly_fields = (
        'code',
        'cdek_uuid',
        'name',
        'pvz_type',
        'cdek_city',
        'address',
        'address_full',
        'address_comment',
        'location_map',
        'postal_code',
        'work_time',
        'work_time_list',
        'work_time_exception_list',
        'phone',
        'phones',
        'is_handout',
        'is_reception',
        'have_cash',
        'have_cashless',
        'weight_min',
        'weight_max',
        'is_active',
        'last_seen_at',
        'raw_data',
    )
    fieldsets = (
        (
            'ПВЗ CDEK',
            {
                'fields': (
                    ('code', 'cdek_uuid'),
                    ('name', 'pvz_type'),
                    'cdek_city',
                    ('postal_code', 'phone'),
                    'address',
                    'address_full',
                    'address_comment',
                )
            },
        ),
        ('Карта', {'fields': ('location_map',)}),
        (
            'График работы',
            {'fields': ('work_time', 'work_time_list', 'work_time_exception_list', 'phones')},
        ),
        (
            'Возможности ПВЗ',
            {
                'fields': (
                    ('is_handout', 'is_reception'),
                    ('have_cash', 'have_cashless'),
                    ('weight_min', 'weight_max'),
                )
            },
        ),
        (
            'Синхронизация',
            {'classes': ('collapse',), 'fields': (('is_active', 'last_seen_at'), 'raw_data')},
        ),
    )

    class Media:
        js = ('common/js/yandex_point_widget.js',)
        css = {'all': ('common/css/yandex_point_widget.css', 'unfold/css/fix-gis-widget.css')}

    @display(description='Координаты')
    def location_map(self, obj):
        if obj is None or obj.location is None:
            return '—'
        return YandexPointWidget().render(
            'cdek_pickup_point_location',
            obj.location,
            attrs={'readonly': True},
        )

    @display(description='Город', ordering='cdek_city__cdek_name', header=True)
    def display_city(self, obj):
        if not obj.cdek_city_id:
            return '—', ''
        region = obj.cdek_city.region.name if obj.cdek_city.region_id else ''
        return obj.cdek_city.cdek_name, region
