from zoneinfo import ZoneInfo
from unittest.mock import patch

from django.test import TestCase, SimpleTestCase

from geo.forms import CityAdminForm
from geo.models import City, Region, Country, District
from geo.schemas import CitySchema, CityShortSchema
from geo.controllers import _validate_city_in_dadata
from geo.services.dadata import MOSCOW_CITY_FIAS_ID, SAINT_PETERSBURG_CITY_FIAS_ID


class CityNameCaseTests(SimpleTestCase):
    def test_city_name_cases(self):
        self.assertEqual(City.generate_name_loct('Екатеринбург'), 'в Екатеринбурге')
        self.assertEqual(City.generate_name_gent('Екатеринбург'), 'из Екатеринбурга')
        self.assertIn('name_gent', CitySchema.model_fields)
        self.assertIn('name_gent', CityShortSchema.model_fields)


class GeoDadataTests(TestCase):
    def setUp(self):
        Country.objects.create(name='Россия', iso_code='RU')

    def dadata_city(self, **overrides):
        data = {
            'country': 'Россия',
            'federal_district': 'Центральный',
            'region': 'Свердловская',
            'region_type': 'обл',
            'region_type_full': 'область',
            'region_with_type': 'Свердловская область',
            'region_iso_code': 'RU-SVE',
            'city': 'Екатеринбург',
            'city_fias_id': '2763c110-cb8b-416a-9dac-ad28a55b4402',
            'city_kladr_id': '6600000100000',
            'city_type_full': 'город',
            'capital_marker': '2',
            'geo_lon': '60.6057',
            'geo_lat': '56.8389',
        }
        data.update(overrides)
        return data

    def test_moscow_from_dadata_is_attached_to_moscow_region(self):
        data = self.dadata_city(
            region='Москва',
            region_type='г',
            region_type_full='город',
            region_with_type='г Москва',
            region_iso_code='RU-MOW',
            city='Москва',
            city_fias_id=MOSCOW_CITY_FIAS_ID,
            city_kladr_id='7700000000000',
            geo_lon='37.6177',
            geo_lat='55.7558',
        )

        city, created = City.get_or_create_from_dadata(data)

        self.assertTrue(created)
        self.assertEqual(city.name, 'Москва')
        self.assertTrue(city.is_city)
        self.assertEqual(city.region.iso_code, 'RU-MOS')
        self.assertEqual(city.region.name, 'Московская область')
        self.assertEqual(city.extra_data['source_region_iso_code'], 'RU-MOW')

    def test_saint_petersburg_from_dadata_is_attached_to_leningrad_region(self):
        data = self.dadata_city(
            federal_district='Северо-Западный',
            region='Санкт-Петербург',
            region_type='г',
            region_type_full='город',
            region_with_type='г Санкт-Петербург',
            region_iso_code='RU-SPE',
            city='Санкт-Петербург',
            city_fias_id=SAINT_PETERSBURG_CITY_FIAS_ID,
            city_kladr_id='7800000000000',
            geo_lon='30.3159',
            geo_lat='59.9391',
        )

        city, created = City.get_or_create_from_dadata(data)

        self.assertTrue(created)
        self.assertEqual(city.name, 'Санкт-Петербург')
        self.assertTrue(city.is_city)
        self.assertEqual(city.region.iso_code, 'RU-LEN')
        self.assertEqual(city.region.name, 'Ленинградская область')
        self.assertEqual(city.extra_data['source_region_iso_code'], 'RU-SPE')

    def test_settlement_from_dadata_is_not_city(self):
        data = self.dadata_city(
            city=None,
            city_fias_id=None,
            city_kladr_id=None,
            city_type_full=None,
            settlement='Косулино',
            settlement_fias_id='4fe857d5-5f36-4f8b-b99f-6b4e7f5e8d01',
            settlement_kladr_id='6600000000100',
            settlement_type_full='село',
            capital_marker='0',
        )

        city, created = City.get_or_create_from_dadata(data)

        self.assertTrue(created)
        self.assertEqual(city.name, 'Косулино')
        self.assertFalse(city.is_city)

    def test_same_named_cities_share_slug(self):
        first, _ = City.get_or_create_from_dadata(
            self.dadata_city(
                region='Пензенская',
                region_with_type='Пензенская область',
                region_iso_code='RU-PNZ',
                city='Заречный',
                city_fias_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                city_kladr_id='5800000200000',
            )
        )
        second, _ = City.get_or_create_from_dadata(
            self.dadata_city(
                city='Заречный',
                city_fias_id='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                city_kladr_id='6600000200000',
            )
        )

        self.assertEqual(first.slug, 'zarechnyi')
        self.assertEqual(second.slug, 'zarechnyi')

    def test_same_named_localities_in_one_region_are_identified_by_fias(self):
        first, _ = City.get_or_create_from_dadata(
            self.dadata_city(
                city='Октябрьский',
                city_fias_id='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                city_kladr_id='6600000200000',
            )
        )
        second_data = self.dadata_city(
            city='Октябрьский',
            city_fias_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
            city_kladr_id='6600000300000',
        )

        second, created = City.get_or_create_from_dadata(second_data)
        repeated, repeated_created = City.get_or_create_from_dadata(second_data)

        self.assertTrue(created)
        self.assertFalse(repeated_created)
        self.assertNotEqual(first, second)
        self.assertEqual(repeated, second)
        self.assertEqual(City.objects.filter(region=second.region, name='Октябрьский').count(), second=2)

    def test_dadata_does_not_rename_existing_region(self):
        country = Country.objects.get(iso_code='RU')
        district = District.objects.create(name='Уральский')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )

        City.get_or_create_from_dadata(self.dadata_city(region_with_type='Свердловская обл'))

        region.refresh_from_db()
        self.assertEqual(region.name, 'Свердловская область')

    @patch('geo.controllers.dadata.suggest')
    def test_city_search_creates_dadata_localities_when_database_has_no_matches(self, suggest):
        suggest.return_value = [
            {'data': self.dadata_city()},
            {
                'data': self.dadata_city(
                    city=None,
                    city_fias_id=None,
                    city_kladr_id=None,
                    city_type_full=None,
                    settlement='Косулино',
                    settlement_fias_id='4fe857d5-5f36-4f8b-b99f-6b4e7f5e8d01',
                    settlement_kladr_id='6600000000100',
                    settlement_type_full='село',
                    capital_marker='0',
                )
            },
        ]

        response = self.client.get('/api/geo/cities/search', {'query': 'Косулино'}, secure=True)

        self.assertEqual(response.status_code, 200, response.content)
        suggest.assert_called_once_with(name='address', query='Косулино', count=10, language='ru')
        self.assertCountEqual(City.objects.values_list('name', flat=True), ['Екатеринбург', 'Косулино'])
        self.assertCountEqual(
            [item['name'] for item in response.json()['items']],
            ['Екатеринбург', 'Косулино'],
        )

    @patch('geo.controllers.dadata.suggest')
    def test_city_search_does_not_call_dadata_when_database_has_matches(self, suggest):
        City.get_or_create_from_dadata(self.dadata_city())

        response = self.client.get('/api/geo/cities/search', {'query': 'Екатеринбург'}, secure=True)

        self.assertEqual(response.status_code, 200, response.content)
        suggest.assert_not_called()

    @patch('geo.controllers.dadata.suggest')
    def test_city_search_does_not_call_dadata_for_invalid_query_length(self, suggest):
        response = self.client.get('/api/geo/cities/search', {'query': 'а' * 65}, secure=True)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['items'], [])
        suggest.assert_not_called()

    def test_admin_form_fetches_dadata_by_fias_before_creating_city(self):
        data = self.dadata_city()
        form = CityAdminForm(
            data={
                'dadata_query': 'Екатеринбург',
                'dadata_fias_id': data['city_fias_id'],
                'is_active': 'on',
            }
        )

        with patch('geo.forms.fetch_dadata_locality', return_value=data) as fetch:
            self.assertTrue(form.is_valid(), form.errors)
            city = form.save()

        fetch.assert_called_once_with(data['city_fias_id'])
        self.assertEqual(city.name, 'Екатеринбург')
        self.assertTrue(city.is_city)
        self.assertEqual(city.map_zoom, 10)

    def test_admin_form_saves_map_zoom(self):
        data = self.dadata_city()
        form = CityAdminForm(
            data={
                'dadata_query': 'Екатеринбург',
                'dadata_fias_id': data['city_fias_id'],
                'map_zoom': '12',
                'is_active': 'on',
            }
        )

        with patch('geo.forms.fetch_dadata_locality', return_value=data):
            self.assertTrue(form.is_valid(), form.errors)
            city = form.save()

        self.assertEqual(city.map_zoom, 12)

    def test_admin_form_supports_admin_save_related_contract(self):
        data = self.dadata_city()
        form = CityAdminForm(
            data={
                'dadata_query': 'Екатеринбург',
                'dadata_fias_id': data['city_fias_id'],
                'is_active': 'on',
            }
        )

        with patch('geo.forms.fetch_dadata_locality', return_value=data):
            self.assertTrue(form.is_valid(), form.errors)
            city = form.save(commit=False)
            form.save_m2m()

        self.assertEqual(city.name, 'Екатеринбург')

    def test_admin_form_uses_region_timezone_when_timezone_is_empty(self):
        region_timezone = ZoneInfo('Asia/Yekaterinburg')
        data = self.dadata_city()
        country = Country.objects.get(iso_code='RU')
        district = District.objects.create(name='Уральский')
        Region.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
            timezone=region_timezone,
        )
        form = CityAdminForm(
            data={
                'dadata_query': 'Екатеринбург',
                'dadata_fias_id': data['city_fias_id'],
                'is_active': 'on',
            }
        )

        with patch('geo.forms.fetch_dadata_locality', return_value=data):
            self.assertTrue(form.is_valid(), form.errors)
            city = form.save()

        self.assertEqual(city.timezone, region_timezone)

    def test_validate_city_accepts_source_region_for_overridden_city(self):
        data = self.dadata_city(
            region='Москва',
            region_type='г',
            region_type_full='город',
            region_with_type='г Москва',
            region_iso_code='RU-MOS',
            source_region_iso_code='RU-MOW',
            city='Москва',
            city_fias_id=MOSCOW_CITY_FIAS_ID,
            city_kladr_id='7700000000000',
        )

        with patch('geo.controllers.fetch_dadata_locality', return_value=data):
            result = _validate_city_in_dadata(MOSCOW_CITY_FIAS_ID, expected_region_iso='RU-MOW')

        self.assertEqual(result['region_iso_code'], 'RU-MOS')
