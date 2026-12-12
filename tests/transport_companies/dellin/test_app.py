from copy import deepcopy
from unittest.mock import Mock, patch

from django.test import override_settings

from tests.order.test_app import OrderTestBase
from transport_companies.common.models import CarrierPickupPoint
from transport_companies.dellin.services import sync_dellin_pickup_points


@override_settings(API_THROTTLE_ENABLED=False)
class DellinPickupTests(OrderTestBase):
    def setUp(self):
        self.city = self.create_city()
        self.terminal = {
            'id': '1',
            'name': 'Терминал',
            'address': 'Улица 1',
            'latitude': str(self.city.location.y),
            'longitude': str(self.city.location.x),
            'giveoutCargo': True,
            'receiveCargo': True,
            'isOffice': False,
            'calcSchedule': {'arrival': '09:00-18:00'},
            'worktables': {'specialWorktable': {'giveout': ['4 ноября — выходной']}},
        }
        self.directory = {
            'city': [
                {
                    'name': self.city.name,
                    'latitude': str(self.city.location.y),
                    'longitude': str(self.city.location.x),
                    'terminals': {'terminal': [self.terminal]},
                }
            ]
        }

    def sync(self, data=None):
        with (
            patch(
                'transport_companies.dellin.services.post',
                return_value=Mock(
                    json=lambda: {
                        'url': 'http://api.dellin.ru/catalog/terminals_v3.json?sk=test',
                        'hash': 'abc',
                    }
                ),
            ),
            patch('transport_companies.dellin.services.get', return_value=Mock(json=lambda: data or self.directory)),
        ):
            return sync_dellin_pickup_points(appkey='test')

    def test_idempotent_sync_publishes_coordinates_and_valid_api_schema(self):
        self.sync()
        first_id = CarrierPickupPoint.objects.get().pk
        self.terminal['name'] = 'Новое имя'
        self.sync()
        point = CarrierPickupPoint.objects.get()
        self.assertEqual(point.pk, first_id)
        self.assertEqual(point.name, 'Новое имя')
        self.assertEqual(point.city_id, self.city.pk)
        self.assertEqual(point.location.x, self.city.location.x)
        response = self.client.get('/api/transport/pickup-points', {'carrier_code': 'dellin'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['work_time_exceptions'][0]['description'], '4 ноября — выходной')

    def test_missing_terminal_deactivated_only_after_complete_success(self):
        self.sync()
        original = CarrierPickupPoint.objects.get()
        self.terminal['id'] = '2'
        self.sync()
        original.refresh_from_db()
        self.assertFalse(original.is_active)
        self.assertTrue(CarrierPickupPoint.objects.get(external_code='2').is_active)
        with self.assertRaises(ValueError):
            self.sync({'city': []})
        self.assertTrue(CarrierPickupPoint.objects.get(external_code='2').is_active)

    def test_office_and_bad_coordinates_are_not_returned_on_map(self):
        for updates in ({'isOffice': True}, {'giveoutCargo': False}, {'latitude': 'nan'}):
            with self.subTest(updates=updates):
                data = deepcopy(self.directory)
                data['city'][0]['terminals']['terminal'][0].update(updates)
                self.sync(data)
                response = self.client.get('/api/transport/pickup-points', {'carrier_code': 'dellin'}, secure=True)
                self.assertEqual(response.json(), [])

    def test_duplicate_codes_and_download_errors_preserve_existing_points(self):
        self.sync()
        data = deepcopy(self.directory)
        data['city'][0]['terminals']['terminal'].append(self.terminal)
        with self.assertRaises(ValueError):
            self.sync(data)
        with patch('transport_companies.dellin.services.post', side_effect=ValueError('Ошибка загрузки')):
            with self.assertRaises(ValueError):
                sync_dellin_pickup_points(appkey='test')
        self.assertEqual(CarrierPickupPoint.objects.filter(is_active=True).count(), 1)

    def test_foreign_download_host_is_rejected(self):
        with patch(
            'transport_companies.dellin.services.post', return_value=Mock(json=lambda: {'url': 'http://localhost/file'})
        ):
            with self.assertRaises(ValueError):
                sync_dellin_pickup_points(appkey='test')
