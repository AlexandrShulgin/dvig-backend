from django.contrib import admin

from geo.forms import CityAdminForm
from geo.models import City, Region, Country, District
from common.admin import (
    related_count,
    BaseModelAdmin,
    ImportExportMixin,
    ReadOnlyModelAdmin,
    ReadOnlyTabularInlineModelAdmin,
)

from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


@admin.register(Country)
class CountryAdmin(ReadOnlyModelAdmin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'name',
        'iso_code',
        'regions_count_display',
        'cities_count_display',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    search_fields = ('name', 'iso_code')

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                regions_count=related_count(Region, 'country_id'),
                cities_count=related_count(City, 'region__country_id'),
            )
        )

    @admin.display(description='Регионов', ordering='regions_count')
    def regions_count_display(self, obj):
        return obj.regions_count

    @admin.display(description='Городов', ordering='cities_count')
    def cities_count_display(self, obj):
        return obj.cities_count


class RegionByDistrictInline(ReadOnlyTabularInlineModelAdmin):
    model = Region


@admin.register(District)
class DistrictAdmin(ReadOnlyModelAdmin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'name',
        'regions_count_display',
        'cities_count_display',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    search_fields = ('name',)

    inlines = (RegionByDistrictInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                regions_count=related_count(Region, 'district_id'),
                cities_count=related_count(City, 'region__district_id'),
            )
        )

    @admin.display(description='Регионов', ordering='regions_count')
    def regions_count_display(self, obj):
        return obj.regions_count

    @admin.display(description='Городов', ordering='cities_count')
    def cities_count_display(self, obj):
        return obj.cities_count


class CityByRegionInline(ReadOnlyTabularInlineModelAdmin):
    model = City
    exclude = ('extra_data',)


@admin.register(Region)
class RegionAdmin(BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'district',
        'iso_code',
        'name',
        'timezone',
        'cities_count_display',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = ('is_active', 'country', 'district')
    list_select_related = ('country', 'district')

    search_fields = ('name', 'iso_code', 'country__name', 'country__iso_code', 'district__name')

    inlines = (CityByRegionInline,)

    readonly_fields = ('id', 'country', 'district', 'name', 'iso_code', 'created_at', 'updated_at')

    fieldsets = (
        (
            None,
            {
                'fields': (
                    ('country', 'district', 'timezone'),
                    ('name', 'iso_code', 'is_active'),
                ),
                'classes': ('wide',),
            },
        ),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(cities_count=related_count(City, 'region_id'))

    @admin.display(description='Городов', ordering='cities_count')
    def cities_count_display(self, obj):
        return obj.cities_count


@admin.register(City)
class CityAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'ordering_display',
        'region',
        'name',
        'name_loct',
        'name_gent',
        'slug',
        'timezone',
        'is_capital',
        'is_city',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        ('region__district', AutocompleteSelectMultipleFilter),
        ('region', AutocompleteSelectMultipleFilter),
        'is_active',
        'is_capital',
        'is_city',
    )

    list_select_related = ('region', 'region__district', 'region__country')
    autocomplete_fields = ('region',)

    search_fields = ('name', 'name_loct', 'name_gent', 'slug', 'region__name', 'region__district__name')

    readonly_fields = (
        'id',
        'region',
        'fias_id',
        'name',
        'location',
        'is_capital',
        'is_city',
        'created_at',
        'updated_at',
    )

    fieldsets = (
        (
            None,
            {
                'fields': (
                    ('region', 'is_capital', 'timezone'),
                    ('name', 'name_loct', 'name_gent'),
                    ('ordering', 'map_zoom', 'is_active'),
                    'location',
                    ('slug', 'fias_id'),
                ),
                'classes': ('wide',),
            },
        ),
        (
            'Системная информация',
            {
                'fields': ('extra_data', ('created_at', 'updated_at')),
            },
        ),
    )

    ordering = ('ordering',)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return (
                (
                    'DaData',
                    {
                        'fields': (
                            'dadata_query',
                            'dadata_fias_id',
                        ),
                        'classes': ('wide',),
                    },
                ),
                (
                    'Параметры',
                    {
                        'fields': (
                            ('timezone', 'ordering', 'map_zoom'),
                            'is_active',
                        ),
                        'classes': ('wide',),
                    },
                ),
            )
        return super().get_fieldsets(request, obj)

    def get_form(self, request, obj=None, **kwargs):
        defaults = {}

        if obj is None:
            defaults['form'] = CityAdminForm

        defaults.update(kwargs)
        return super().get_form(request, obj, **defaults)

    def save_form(self, request, form, change):
        if not change and isinstance(form, CityAdminForm):
            return form.save()

        return super().save_form(request, form, change)

    def save_model(self, request, obj, form, change):
        if not change and isinstance(form, CityAdminForm):
            return None

        return super().save_model(request, obj, form, change)

    @admin.display(description='№', ordering='ordering')
    def ordering_display(self, obj):
        return obj.ordering
