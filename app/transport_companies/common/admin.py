from django.conf import settings
from django.urls import path, reverse
from django.contrib import admin
from django.shortcuts import redirect
from django.core.exceptions import PermissionDenied

from common.admin import BaseModelAdmin, ReadOnlyModelAdmin
from transport_companies.choices import get_transport_company_choices

from .models import DeliveryRoute, CarrierPickupPoint
from .constants import PICKUP_POINT_SEARCH_RADIUS_KM

from unfold.decorators import action


@admin.register(CarrierPickupPoint)
class CarrierPickupPointAdmin(ReadOnlyModelAdmin):
    actions_list = ['open_map']
    readonly_fields = ('location_map',)
    exclude = ('location',)
    list_display = ('id', 'carrier_code', 'external_code', 'city', 'address', 'is_active', 'last_seen_at')
    search_fields = ('external_code', 'address', 'name')
    list_filter = ('carrier_code', 'is_active')
    list_select_related = ('city',)

    @property
    def media(self):
        return super().media + self.gis_widget(**self.gis_widget_kwargs).media

    @admin.display(description='Координаты')
    def location_map(self, obj):
        if obj is None or obj.location is None:
            return '—'
        return self.gis_widget(**self.gis_widget_kwargs).render(
            'carrier_pickup_point_location',
            obj.location,
            attrs={'id': 'id_carrier_pickup_point_location', 'readonly': True, 'disabled': True},
        )

    def get_urls(self):
        return [
            path(
                'map/',
                self.admin_site.admin_view(self.map_view),
                name='transport_common_carrierpickuppoint_map',
            ),
            *super().get_urls(),
        ]

    @action(description='Карта ПВЗ перевозчиков', icon='map', permissions=['view'])
    def open_map(self, request):
        return redirect(reverse('admin:transport_common_carrierpickuppoint_map', current_app=self.admin_site.name))

    def map_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return self.render_admin_page(
            request,
            'admin/transport_common/carrierpickuppoint/map.html',
            {
                'title': 'Карта ПВЗ перевозчиков',
                'changelist_url': reverse(
                    'admin:transport_common_carrierpickuppoint_changelist', current_app=self.admin_site.name
                ),
                'change_url_template': reverse(
                    'admin:transport_common_carrierpickuppoint_change', args=[0], current_app=self.admin_site.name
                ),
                'yandex_maps_api_key': settings.YANDEX_MAPS_API_KEY,
                'carriers': get_transport_company_choices(),
                'api_url': reverse('dvig:carrier_pickup_points'),
                'search_radius_km': PICKUP_POINT_SEARCH_RADIUS_KM,
            },
        )


@admin.register(DeliveryRoute)
class DeliveryRouteAdmin(BaseModelAdmin):
    list_display = (
        'carrier_code',
        'from_city',
        'to_city',
        'period_min_days',
        'period_max_days',
        'handoff_minutes',
        'is_active',
    )
    autocomplete_fields = ('from_city', 'to_city')
    search_fields = ('carrier_code', 'from_city__name', 'to_city__name')
