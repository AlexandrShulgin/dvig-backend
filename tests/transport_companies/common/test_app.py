from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point
from django.contrib.auth.models import Permission

from tests.order.test_app import OrderTestBase
from transport_companies.choices import get_transport_company_choices
from transport_companies.common.models import DeliveryRoute, CarrierPickupPoint


class CarrierCodeChoicesTests(SimpleTestCase):
    def test_fields_resolve_registered_carriers_lazily_and_validate_codes(self):
        carriers = [
            SimpleNamespace(name='transport_companies.future', label='future', verbose_name='Будущий перевозчик'),
            SimpleNamespace(name='transport_companies.common', label='transport_common'),
        ]
        for model in (CarrierPickupPoint, DeliveryRoute):
            field = model._meta.get_field('carrier_code')
            with self.subTest(model=model.__name__):
                self.assertIn('cdek', dict(field.choices))
                with patch('transport_companies.choices.apps.get_app_configs', return_value=carriers):
                    self.assertEqual(dict(field.choices), {'future': 'Будущий перевозчик'})
                    self.assertEqual(field.clean('future', None), 'future')
                    with self.assertRaises(ValidationError):
                        field.clean('cdek', None)


@override_settings(API_THROTTLE_ENABLED=False)
class CarrierPointsTests(OrderTestBase):
    def setUp(self):
        self.city = self.create_city()
        self.point = CarrierPickupPoint.objects.create(
            carrier_code='cdek',
            external_code='1',
            city=self.city,
            name='Пункт',
            address='Адрес',
            location=Point(60, 56),
        )
        self.other = CarrierPickupPoint.objects.create(
            carrier_code='other',
            external_code='1',
            city=self.city,
            name='Другой',
            address='Адрес',
            location=Point(61, 57),
        )

    def test_points_are_paginated_and_normalized(self):
        response = self.client.get('/api/transport/pickup-points', {'limit': 1}, secure=True)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['external_code'], '1')
        self.assertEqual(data[0]['location']['longitude'], 60)
        second = self.client.get('/api/transport/pickup-points', {'after_id': data[0]['id']}, secure=True)
        self.assertEqual(second.json()[0]['id'], self.other.pk)

    def test_bbox_and_carrier_filter(self):
        response = self.client.get(
            '/api/transport/pickup-points',
            {
                'carrier_code': 'cdek',
                'bbox': '59,55,60.5,56.5',
            },
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([point['id'] for point in response.json()], [self.point.pk])

    def test_distance_sort_and_cursor_do_not_skip_lower_ids(self):
        near = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='nearer', city=self.city, location=Point(60, 56.01)
        )
        same_distance = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='same-distance', city=self.city, location=near.location
        )
        params = {'latitude': 56.01, 'longitude': 60, 'limit': 1}
        expected = [near.pk, same_distance.pk, self.point.pk]
        actual = []
        for _ in expected:
            response = self.client.get('/api/transport/pickup-points', params, secure=True)
            self.assertEqual(response.status_code, 200)
            actual.append(response.json()[0]['id'])
            params['after_id'] = actual[-1]
        self.assertEqual(actual, expected)
        self.assertEqual(self.client.get('/api/transport/pickup-points', params, secure=True).json(), [])

    def test_distance_cursor_outside_filters_returns_empty_page(self):
        params = {'latitude': 56, 'longitude': 60, 'after_id': self.other.pk}
        response = self.client.get('/api/transport/pickup-points', params, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_invalid_bbox_and_limit_are_rejected(self):
        for params in ({'bbox': 'nan,0,1,1'}, {'bbox': '61,56,60,57'}, {'limit': 501}):
            with self.subTest(params=params):
                response = self.client.get('/api/transport/pickup-points', params, secure=True)
                self.assertEqual(response.status_code, 422)

    def test_closed_point_is_hidden(self):
        self.point.is_active = False
        self.point.save()
        response = self.client.get('/api/transport/pickup-points', {'carrier_code': 'cdek'}, secure=True)
        self.assertEqual(response.json(), [])

    def test_radius_filters_before_pagination_and_combines_with_other_filters(self):
        near = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='near', city=self.city, location=Point(60, 56.67)
        )
        CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='far', city=self.city, location=Point(60, 56.68)
        )
        for index, fields in enumerate(({'is_active': False}, {'is_handout': False}, {'location': None})):
            CarrierPickupPoint.objects.create(
                carrier_code='cdek',
                external_code=f'hidden-{index}',
                city=self.city,
                **{'location': Point(60, 56), **fields},
            )
        params = {'latitude': 56, 'longitude': 60, 'city_id': self.city.pk, 'carrier_code': 'cdek', 'limit': 1}
        response = self.client.get('/api/transport/pickup-points', params, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([point['id'] for point in response.json()], [self.point.pk])
        response = self.client.get('/api/transport/pickup-points', {**params, 'after_id': self.point.pk}, secure=True)
        self.assertEqual([point['id'] for point in response.json()], [near.pk])
        response = self.client.get('/api/transport/pickup-points', {**params, 'bbox': '60.5,56,61.5,57'}, secure=True)
        self.assertEqual(response.json(), [])

    def test_coordinates_must_be_paired_finite_and_within_range(self):
        for params in (
            {'latitude': 56},
            {'longitude': 60},
            {'latitude': 91, 'longitude': 60},
            {'latitude': 56, 'longitude': -181},
            {'latitude': 'nan', 'longitude': 60},
            {'latitude': 56, 'longitude': 'inf'},
        ):
            with self.subTest(params=params):
                response = self.client.get('/api/transport/pickup-points', params, secure=True)
                self.assertEqual(response.status_code, 422)

    def test_zero_coordinates_are_valid(self):
        point = CarrierPickupPoint.objects.create(carrier_code='cdek', external_code='zero', location=Point(0, 0))
        response = self.client.get('/api/transport/pickup-points', {'latitude': 0, 'longitude': 0}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [point.pk])

    @override_settings(
        YANDEX_MAPS_API_KEY='test-key',
        YANDEX_MAPS_USE=True,
        STORAGES={
            **settings.STORAGES,
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
        },
    )
    def test_map_requires_model_permission_and_keeps_imported_points_readonly(self):
        user = self.create_user(2)
        user.is_staff = True
        user.save()
        self.client.force_login(user)
        url = reverse('admin:transport_common_carrierpickuppoint_map')
        self.assertEqual(self.client.get(url, secure=True).status_code, 403)
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label='transport_common', codename='view_carrierpickuppoint')
        )
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'carrier_pickup_map.js')
        self.assertContains(response, 'data-radius-km="75"')
        self.assertContains(response, 'радиусе 75 км')
        self.assertEqual(response.context_data['api_url'], '/api/transport/pickup-points')
        from project.unfold import SIDEBAR_NAVIGATION

        section = next(item for item in SIDEBAR_NAVIGATION if item.get('title') == 'Транспортные компании')
        self.assertTrue(section['permission'](response.wsgi_request))
        link = next(item for item in section['items'] if item['title'] == 'Карта ПВЗ перевозчиков')
        self.assertTrue(link['permission'](response.wsgi_request))
        self.assertEqual(str(link['link']), url)
        detail_url = reverse('admin:transport_common_carrierpickuppoint_change', args=[self.point.pk])
        response = self.client.get(detail_url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-yandex-point-widget')
        self.assertContains(response, 'data-readonly="true"')
        self.assertContains(response, 'common/js/yandex_point_widget.js')
        self.assertEqual(self.client.post(detail_url, {'address': 'Changed'}, secure=True).status_code, 403)
        self.point.refresh_from_db()
        self.assertEqual(self.point.address, 'Адрес')

    @override_settings(YANDEX_MAPS_API_KEY='')
    def test_map_without_key_explains_configuration(self):
        user = self.create_user(3)
        user.is_staff = True
        user.is_superuser = True
        user.save()
        self.client.force_login(user)
        response = self.client.get(reverse('admin:transport_common_carrierpickuppoint_map'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Не задан YANDEX_MAPS_API_KEY')
        self.assertNotContains(response, 'api-maps.yandex.ru')

    def test_shared_app_is_not_a_carrier(self):
        self.assertNotIn('transport_common', dict(get_transport_company_choices()))

    def test_new_admin_pages_render_for_superuser(self):
        from django.urls import reverse

        user = self.create_user(1)
        user.is_staff = True
        user.is_superuser = True
        user.save()
        self.client.force_login(user)
        for name in (
            'transport_common_carrierpickuppoint_changelist',
            'transport_common_deliveryroute_changelist',
            'payment_paymentrefund_changelist',
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(f'admin:{name}'), secure=True)
                self.assertEqual(response.status_code, 200)
