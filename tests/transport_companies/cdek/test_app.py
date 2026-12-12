from uuid import uuid4
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point

from geo.models import City, Region, Country, District
from transport_companies.cdek.tasks import sync_cdek_reference_data_task
from transport_companies.cdek.models import CDEKCity, CDEKRegion, CDEKCountry, CDEKPickupPoint
from transport_companies.cdek.services import (
    link_cdek_cities,
    sync_cdek_cities,
    sync_cdek_regions,
    sync_cdek_pickup_points,
)
from transport_companies.cdek.exceptions import CDEKError


class APIObject:
    """Минимальная модель ответа CDEK для тестов сервиса"""

    def __init__(self, data: dict):
        self.data = data

    def model_dump(self, **kwargs) -> dict:
        return self.data


@override_settings(CDEK_SYNC_COUNTRY_CODES=('RU',))
class CDEKSyncTests(TestCase):
    def setUp(self):
        self.country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='Уральский федеральный округ')
        self.region = Region.objects.create(
            country=self.country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        self.fias_id = uuid4()
        self.city = City.objects.create(
            region=self.region,
            fias_id=self.fias_id,
            name='Екатеринбург',
            name_loct='в Екатеринбурге',
            name_gent='из Екатеринбурга',
            location=Point(60.597465, 56.838011),
        )
        self.cdek_country = CDEKCountry.objects.create(code='RU', name='Россия')
        self.cdek_region = CDEKRegion.objects.create(
            country=self.cdek_country,
            cdek_code=66,
            name='Свердловская область',
            kladr_region_code='6600000000000',
        )

    def _region_data(self, **overrides) -> dict:
        data = {
            'country_code': 'RU',
            'country': 'Россия',
            'region': 'Свердловская область',
            'region_code': 66,
            'kladr_region_code': '6600000000000',
        }
        data.update(overrides)
        return data

    def _city_data(self, **overrides) -> dict:
        data = {
            'code': 250,
            'city_uuid': str(uuid4()),
            'city': 'Екатеринбург',
            'country_code': 'RU',
            'country': 'Россия',
            'region': 'Свердловская область',
            'region_code': 66,
            'sub_region': '',
            'kladr_region_code': '6600000000000',
            'fias_guid': str(self.fias_id),
            'longitude': 60.597465,
            'latitude': 56.838011,
            'time_zone': 'Asia/Yekaterinburg',
            'payment_limit': 100000,
        }
        data.update(overrides)
        return data

    def _pickup_point_data(self, **overrides) -> dict:
        data = {
            'code': 'EKB1',
            'uuid': str(uuid4()),
            'note': 'На Ленина',
            'address_comment': 'Первый этаж',
            'type': 'PVZ',
            'work_time': 'Пн-Пт 09:00-18:00',
            'work_time_list': [{'day': 1, 'time': '09:00/18:00'}],
            'work_time_exception_list': [
                {
                    'date_start': '2026-01-01',
                    'date_end': '2026-01-01',
                    'time_start': None,
                    'time_end': None,
                    'is_working': False,
                }
            ],
            'phones': [{'number': '+73430000000'}],
            'is_handout': True,
            'is_reception': True,
            'have_cash': True,
            'have_cashless': True,
            'weight_min': 0.1,
            'weight_max': 30,
            'location': {
                'city_code': 250,
                'address': 'ул. Ленина, 1',
                'address_full': 'Россия, Екатеринбург, ул. Ленина, 1',
                'postal_code': '620000',
                'longitude': 60.6,
                'latitude': 56.84,
            },
        }
        data.update(overrides)
        return data

    @patch('transport_companies.cdek.services.get_cdek_client')
    def test_region_sync_normalizes_country_and_links_geography(self, get_client):
        client = Mock()
        client.location.regions.return_value = [APIObject(self._region_data())]
        get_client.return_value = client

        self.assertEqual(sync_cdek_regions(), {'countries': 1, 'regions': 1})
        link_cdek_cities()

        self.cdek_country.refresh_from_db()
        self.cdek_region.refresh_from_db()
        self.assertEqual(self.cdek_country.country, self.country)
        self.assertEqual(self.cdek_region.region, self.region)

    @patch('transport_companies.cdek.services.get_cdek_client')
    def test_city_sync_paginates_saves_coordinates_and_links_by_fias(self, get_client):
        client = Mock()
        client.location.cities.side_effect = [[APIObject(self._city_data())], []]
        get_client.return_value = client

        self.assertEqual(sync_cdek_cities(page_size=1), 1)
        self.assertEqual(link_cdek_cities(), {'fias': 1, 'name': 0})

        cdek_city = CDEKCity.objects.get(cdek_code=250)
        self.assertEqual(cdek_city.city, self.city)
        self.assertEqual(cdek_city.location.x, 60.597465)
        self.assertEqual(cdek_city.location.y, 56.838011)
        self.assertEqual(client.location.cities.call_count, 2)

    def test_city_link_uses_only_unambiguous_name_and_preserves_manual_link(self):
        other_city = City.objects.create(
            region=self.region,
            fias_id=uuid4(),
            name='Берёзовский',
            name_loct='в Берёзовском',
            name_gent='из Берёзовского',
            location=Point(60.8, 56.9),
        )
        by_name = CDEKCity.objects.create(
            cdek_code=250,
            cdek_name=' Екатеринбург ',
            region=self.cdek_region,
        )
        manual = CDEKCity.objects.create(cdek_code=251, cdek_name='Другой', city=other_city)

        self.assertEqual(link_cdek_cities(), {'fias': 0, 'name': 1})
        by_name.refresh_from_db()
        manual.refresh_from_db()
        self.assertEqual(by_name.city, self.city)
        self.assertEqual(manual.city, other_city)

    @patch('transport_companies.cdek.services.get_cdek_client')
    def test_pickup_point_sync_saves_map_and_schedule_data(self, get_client):
        cdek_city = CDEKCity.objects.create(
            cdek_code=250,
            cdek_name='Екатеринбург',
            region=self.cdek_region,
            city=self.city,
        )
        stale = CDEKPickupPoint.objects.create(
            code='OLD',
            name='Старый',
            address='Старый адрес',
            cdek_city=cdek_city,
        )
        client = Mock()
        client.office.get.side_effect = [
            {'result': [APIObject(self._pickup_point_data())]},
            {'result': []},
        ]
        get_client.return_value = client

        self.assertEqual(sync_cdek_pickup_points(page_size=1), 1)

        point = CDEKPickupPoint.objects.get(code='EKB1')
        stale.refresh_from_db()
        self.assertEqual(point.location.x, 60.6)
        self.assertEqual(point.location.y, 56.84)
        self.assertEqual(point.work_time_list, [{'day': 1, 'time': '09:00/18:00'}])
        self.assertFalse(point.work_time_exception_list[0]['is_working'])
        self.assertEqual(point.phone, '+73430000000')
        self.assertFalse(stale.is_active)

    @patch('transport_companies.cdek.services.get_cdek_client')
    def test_pickup_point_sync_does_not_deactivate_on_api_error(self, get_client):
        cdek_city = CDEKCity.objects.create(cdek_code=250, cdek_name='Екатеринбург', region=self.cdek_region)
        point = CDEKPickupPoint.objects.create(code='KEEP', name='ПВЗ', address='Адрес', cdek_city=cdek_city)
        get_client.return_value.office.get.side_effect = RuntimeError('network error')

        with self.assertRaises(CDEKError):
            sync_cdek_pickup_points()

        point.refresh_from_db()
        self.assertTrue(point.is_active)

    @patch('transport_companies.cdek.services.get_cdek_client')
    def test_full_pickup_point_sync_rejects_suspicious_empty_response(self, get_client):
        cdek_city = CDEKCity.objects.create(cdek_code=250, cdek_name='Екатеринбург', region=self.cdek_region)
        point = CDEKPickupPoint.objects.create(code='KEEP', name='ПВЗ', address='Адрес', cdek_city=cdek_city)
        get_client.return_value.office.get.return_value = {'result': []}

        with self.assertRaisesMessage(CDEKError, 'пустой справочник ПВЗ'):
            sync_cdek_pickup_points()

        point.refresh_from_db()
        self.assertTrue(point.is_active)

    def test_public_api_returns_only_active_points_with_coordinates_for_city(self):
        cdek_city = CDEKCity.objects.create(
            cdek_code=250,
            cdek_name='Екатеринбург',
            region=self.cdek_region,
            city=self.city,
        )
        point = CDEKPickupPoint.objects.create(
            code='EKB1',
            name='На Ленина',
            address='ул. Ленина, 1',
            cdek_city=cdek_city,
            location=Point(60.6, 56.84),
            work_time_list=[{'day': 1, 'time': '09:00/18:00'}],
        )
        CDEKPickupPoint.objects.create(
            code='NO-COORDS',
            name='Без координат',
            address='Адрес',
            cdek_city=cdek_city,
        )

        response = self.client.get(
            '/api/transport/cdek/pickup-points',
            {'city_id': self.city.id},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['id'], point.id)
        self.assertEqual(response.json()[0]['location']['longitude'], 60.6)

    @patch('transport_companies.cdek.tasks.sync_cdek_reference_data')
    @patch('transport_companies.cdek.tasks.redis_lock')
    def test_reference_task_uses_project_redis_lock(self, redis_lock, sync_reference_data):
        redis_lock.return_value = nullcontext()
        sync_reference_data.return_value = {'cities': 1, 'pickup_points': 1, 'linked': {'fias': 1, 'name': 0}}

        sync_cdek_reference_data_task.run()

        redis_lock.assert_called_once_with('cdek:reference-sync', timeout=60 * 60 * 6)
        sync_reference_data.assert_called_once_with()

    def test_admin_pages_render_sync_actions_for_superuser(self):
        user = get_user_model().objects.create_superuser(
            username='cdek-admin',
            email='cdek-admin@example.com',
            password='password',
            first_name='CDEK',
            last_name='Admin',
            phone='+79990000000',
        )
        cdek_city = CDEKCity.objects.create(cdek_code=250, cdek_name='Екатеринбург', region=self.cdek_region)
        pickup_point = CDEKPickupPoint.objects.create(
            code='EKB-MAP',
            name='ПВЗ на карте',
            address='ул. Карта, 1',
            cdek_city=cdek_city,
            location=Point(60.6, 56.84),
        )
        self.client.force_login(user)

        list_response = self.client.get(reverse('admin:cdek_cdekcity_changelist'), secure=True)
        detail_response = self.client.get(reverse('admin:cdek_cdekcity_change', args=(cdek_city.pk,)), secure=True)
        point_response = self.client.get(
            reverse('admin:cdek_cdekpickuppoint_change', args=(pickup_point.pk,)), secure=True
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, 'Обновить все данные CDEK')
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, 'Обновить ПВЗ города')
        self.assertEqual(point_response.status_code, 200)
        self.assertContains(point_response, 'График работы')
        self.assertContains(point_response, 'data-yandex-point-widget')
        self.assertContains(point_response, 'data-readonly="true"')
