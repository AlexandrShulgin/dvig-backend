from io import BytesIO
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from importlib import import_module
from contextlib import nullcontext
from unittest.mock import patch, MagicMock

from django.db import connection
from django.apps import apps as django_apps
from django.test import TestCase, SimpleTestCase, override_settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point

import pandas as pd

from PIL import Image

from etl.models import ETL, ETLStatus
from geo.models import (
    City,
    Region as GeoRegion,
    Country as GeoCountry,
    District as GeoDistrict,
)
from common.locks import LockNotAcquiredError
from seller.models import Seller, Warehouse, SellerBranch, WarehouseTypeChoices
from catalog.models import (
    Unit as CatalogUnit,
    Brand as CatalogBrand,
    Picture,
    Product,
    Category,
    PartType as CatalogPartType,
    Attribute,
    ProductStock,
    AttributeChoice,
    ProductAnalogue,
    ProductAttributeValue,
    ProductVehicleFitment,
    GrammaticalFormChoices,
    ProductRelationTypeChoices,
)
from vehicle.models import Body, Mark, Model, Engine, Region, BodyType, Generation, Modification, GenerationStage
from suppliers.pricing import calc_price
from suppliers.autotrade import etl, tasks
from suppliers.autotrade.etl import (
    AutoTradeExcelETL,
    AutoTradeFullExcelETL,
    AutoTradeWarehouseETL,
    AutoTradeAnaloguesAPIETL,
    AutoTradeCatalogPublishETL,
    AutoTradeApplicabilityAPIETL,
    AutoTradeAvailabilityUpdateETL,
    AutoTradeAllProductsAPIUpdateETL,
    AutoTradeExcelPriceStockUpdateETL,
)
from suppliers.common.client import supplier_rate_limit
from suppliers.autotrade.tasks import parse_autotrade_bool
from suppliers.autotrade.client import (
    AutoTradeClient,
    HISHEL_CACHE_TTL,
    AutoTradeAPIError,
    AUTOTRADE_RATE_LIMIT_INTERVAL,
)
from suppliers.autotrade.images import download_images
from suppliers.autotrade.models import (
    ATCar,
    ATMark,
    ATPart,
    ATUnit,
    ATBrand,
    ATModel,
    ATStock,
    ATCountry,
    ATBodyType,
    ATPartType,
    ATProperty,
    ATWarehouse,
    ATPropertyKey,
    ATPartRelation,
    ATPropertyValueMapping,
    ATPartRelationTypeChoices,
)
from suppliers.autotrade.publisher import (
    PublishStats,
    publish_autotrade_parts,
    get_publishable_parts_queryset,
    sync_autotrade_product_analogues,
)
from suppliers.autotrade.normalizers import normalize_part_name


User = get_user_model()


def make_image_bytes(color='red') -> bytes:
    buffer = BytesIO()
    image = Image.new('RGB', (4, 4), color=color)
    image.save(buffer, format='JPEG')
    image.close()
    return buffer.getvalue()


class FakeImageClient:
    def __init__(self, images: dict[str, bytes]):
        self.images = images
        self.requested_urls: list[str] = []

    def request_bytes(self, url: str) -> bytes:
        self.requested_urls.append(url)
        if url not in self.images:
            raise RuntimeError(f'Image not found: {url}')
        return self.images[url]


def make_autotrade_client(warehouses: dict):
    class FakeAutoTradeClient:
        def __init__(self, auth_key: str):
            self.auth_key = auth_key

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return None

        def getStoragesList(self):
            return warehouses

    return FakeAutoTradeClient


class FakePrivateStorage:
    def save(self, name: str, content):
        self.saved_name = name
        self.saved_content = content
        return name

    def delete(self, name: str):
        self.deleted_name = name


class AutoTradeClientTests(SimpleTestCase):
    def test_rate_limit_records_request_start_without_post_request_delay(self):
        redis = MagicMock()
        redis.get.return_value = None
        with (
            patch('suppliers.common.client.redis_lock', return_value=nullcontext()),
            patch('suppliers.common.client.get_redis_connection', return_value=redis),
            patch('suppliers.common.client.time.time', return_value=100.0),
            patch('suppliers.common.client.time.sleep') as rate_sleep,
            supplier_rate_limit('autotrade', min_interval=1.0),
        ):
            redis.set.assert_called_once()

        rate_sleep.assert_not_called()
        redis.set.assert_called_once()

    def test_build_params_uses_keyword_arguments(self):
        self.assertEqual(
            first=AutoTradeClient._build_params(args=(), kwargs={'foo': 'bar'}),
            second={'foo': 'bar'},
        )

    def test_build_params_merges_single_mapping_argument_with_kwargs(self):
        self.assertEqual(
            first=AutoTradeClient._build_params(args=({'foo': 'bar'},), kwargs={'baz': 1}),
            second={'foo': 'bar', 'baz': 1},
        )

    def test_build_params_rejects_positional_values(self):
        with self.assertRaises(TypeError):
            AutoTradeClient._build_params(args=('bad',), kwargs={})

    @override_settings(DEBUG=True)
    def test_request_uses_hishel_ttl_and_body_cache_key(self):
        response = SimpleNamespace(status_code=200, extensions={}, json=lambda: {'items': []})

        with AutoTradeClient(auth_key='token') as client:
            with (
                patch.object(client._client, 'post', return_value=response) as post,
                patch('suppliers.autotrade.client.supplier_rate_limit', return_value=nullcontext()),
            ):
                client._request({'auth_key': 'token', 'method': 'getItemsByQuery'})

        post.assert_called_once_with(
            'https://api2.autotrade.su/?json',
            data={'data': '{"auth_key": "token", "method": "getItemsByQuery"}'},
            extensions={'caching': {'ttl': HISHEL_CACHE_TTL}},
        )

    @override_settings(DEBUG=False)
    def test_request_retries_after_http_429(self):
        too_many_requests = SimpleNamespace(status_code=429, text='Too Many Requests', extensions={})
        success = SimpleNamespace(status_code=200, text='', extensions={})

        with (
            AutoTradeClient(auth_key='token') as client,
            patch.object(client._client, 'post', side_effect=[too_many_requests, success]) as post,
            patch(
                'suppliers.autotrade.client.supplier_rate_limit',
                return_value=nullcontext(),
            ) as rate_limit,
            patch('time.sleep') as sleep,
        ):
            response = client._request({'auth_key': 'token', 'method': 'getItemsByQuery'})

        self.assertIs(response, success)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(rate_limit.call_count, 2)
        rate_limit.assert_called_with(
            'autotrade',
            min_interval=AUTOTRADE_RATE_LIMIT_INTERVAL,
            scope=client._rate_limit_scope,
        )
        sleep.assert_called_once_with(2.0)

    def test_call_wraps_method_parameters_in_params(self):
        response = SimpleNamespace(json=lambda: {'items': []})

        with (
            AutoTradeClient(auth_key='token') as client,
            patch.object(client, '_request', return_value=response) as request,
        ):
            result = client.getItemsByQuery(q=['A-1'], storages=[1])

        self.assertEqual(first=result, second={'items': []})
        request.assert_called_once_with(
            {
                'auth_key': 'token',
                'method': 'getItemsByQuery',
                'params': {
                    'q': ['A-1'],
                    'storages': [1],
                },
            }
        )

    def test_call_retries_api_rate_limit_error(self):
        rate_limited = SimpleNamespace(json=lambda: {'code': 7, 'message': 'Превышено ограничение'})
        success = SimpleNamespace(json=lambda: {'items': []})

        with (
            AutoTradeClient(auth_key='token') as client,
            patch.object(client, '_request', side_effect=[rate_limited, success]) as request,
            patch('time.sleep') as sleep,
        ):
            result = client.getStocksAndPrices(items={})

        self.assertEqual(result, {'items': []})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(2.0)

    def test_raise_for_api_error_raises_for_error_field(self):
        with self.assertRaisesMessage(AutoTradeAPIError, 'AutoTrade API error: bad token'):
            AutoTradeClient._raise_for_api_error({'error': 'bad token'})

    def test_raise_for_api_error_raises_for_code_field(self):
        with self.assertRaisesMessage(AutoTradeAPIError, 'AutoTrade API error 13000, 13001'):
            AutoTradeClient._raise_for_api_error(
                {
                    'code': '13000, 13001',
                    'message': "Пропущен входной параметр - q, Входной параметр 'q' не может быть пустым",
                }
            )

    def test_raise_for_api_error_raises_for_failed_status(self):
        with self.assertRaisesMessage(AutoTradeAPIError, 'AutoTrade API error response'):
            AutoTradeClient._raise_for_api_error({'status': 'failed'})


class AutoTradeTasksTests(SimpleTestCase):
    def test_update_availability_from_api_runs_etl_under_lock(self):
        self.assertEqual(
            AutoTradeAvailabilityUpdateETL.concurrency_key,
            AutoTradeAllProductsAPIUpdateETL.concurrency_key,
        )

        with (
            patch('suppliers.autotrade.tasks.etl_lock', return_value=nullcontext()) as lock,
            patch('suppliers.autotrade.tasks.mark_interrupted_runs') as recover,
            patch('suppliers.autotrade.etl.AutoTradeAvailabilityUpdateETL') as etl_cls,
        ):
            etl_cls.concurrency_key = AutoTradeAvailabilityUpdateETL.concurrency_key
            etl_cls.concurrency_timeout = AutoTradeAvailabilityUpdateETL.concurrency_timeout
            tasks.update_availability_from_api()

        lock.assert_called_once_with(AutoTradeAvailabilityUpdateETL.concurrency_key)
        recover.assert_called_once_with(AutoTradeAvailabilityUpdateETL.concurrency_key)
        etl_cls.return_value.start.assert_called_once_with()

    def test_update_availability_from_api_skips_when_locked(self):
        with (
            patch('suppliers.autotrade.tasks.etl_lock', side_effect=LockNotAcquiredError('locked')),
            patch('suppliers.autotrade.etl.AutoTradeAvailabilityUpdateETL') as etl_cls,
        ):
            tasks.update_availability_from_api()

        etl_cls.assert_not_called()


class NormalizePartNameTests(SimpleTestCase):
    """Тесты нормализации позиций в скобках названий запчастей AutoTrade"""

    def test_extracts_front_and_drops_both_sides(self):
        result = normalize_part_name(
            'Амортизатор Mitsubishi Pajero 91-00 / Challenger 96-01 (Спереди/ Справа=Слева)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Mitsubishi Pajero 91-00 / Challenger 96-01 (передний)')

    def test_extracts_rear_and_drops_both_sides(self):
        result = normalize_part_name(
            'Амортизатор Hyundai Elantra 15-20 (Сзади/ Справа=Слева)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Hyundai Elantra 15-20 (задний)')

    def test_drops_both_sides_when_no_position(self):
        result = normalize_part_name(
            'Амортизатор Opel Mokka 12-15 (Справа=Слева)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Opel Mokka 12-15')

    def test_extracts_front_position_only(self):
        result = normalize_part_name(
            'Амортизатор Opel Vectra 88-95 (Спереди)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Opel Vectra 88-95 (передний)')

    def test_extracts_rear_position_only(self):
        result = normalize_part_name(
            'Амортизатор Toyota Highlander 13-20 (Сзади)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Toyota Highlander 13-20 (задний)')

    def test_keeps_unknown_parens_unchanged(self):
        result = normalize_part_name(
            'Фильтр масляный Toyota Camry 18-23 (Картридж)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Фильтр масляный Toyota Camry 18-23 (Картридж)')

    def test_no_parens_returns_same(self):
        result = normalize_part_name(
            'Тормозные колодки Toyota Camry 18-23',
            grammatical_form=GrammaticalFormChoices.PLURAL,
        )
        self.assertEqual(result, 'Тормозные колодки Toyota Camry 18-23')

    def test_returns_none_for_empty_input(self):
        self.assertIsNone(
            normalize_part_name(
                '',
                grammatical_form=GrammaticalFormChoices.MASCULINE,
            )
        )

    def test_handles_left_individual(self):
        result = normalize_part_name(
            'Фара Toyota Camry 18-23 (Слева)',
            grammatical_form=GrammaticalFormChoices.FEMININE,
        )
        self.assertEqual(result, 'Фара Toyota Camry 18-23 (левая)')

    def test_handles_right_individual(self):
        result = normalize_part_name(
            'Фара Toyota Camry 18-23 (Справа)',
            grammatical_form=GrammaticalFormChoices.FEMININE,
        )
        self.assertEqual(result, 'Фара Toyota Camry 18-23 (правая)')

    def test_handles_upper(self):
        result = normalize_part_name(
            'Рычаг Toyota Camry 18-23 (Верхний)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Рычаг Toyota Camry 18-23 (верхний)')

    def test_normalizes_top_position(self):
        result = normalize_part_name(
            'Петля двери Toyota Camry 01-06 (передний / левый / Сверху)',
            grammatical_form=GrammaticalFormChoices.FEMININE,
        )

        self.assertEqual(result, 'Петля двери Toyota Camry 01-06 (передняя / левая / верхняя)')

    def test_drops_both_sides_and_keeps_4wd(self):
        result = normalize_part_name(
            'Амортизатор Toyota Land Cruiser 03-09 (Справа=Слева/ Сзади/ 4WD)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Toyota Land Cruiser 03-09 (задний / 4WD)')

    def test_drops_both_sides_and_keeps_2wd(self):
        result = normalize_part_name(
            'Амортизатор Nissan Navara 05-15 (Справа=Слева/ Сзади/ 2WD)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Nissan Navara 05-15 (задний / 2WD)')

    def test_front_with_4wd(self):
        result = normalize_part_name(
            'Амортизатор Mitsubishi L200 06-15 (Справа=Слева/ Спереди/ 4WD)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Mitsubishi L200 06-15 (передний / 4WD)')

    def test_both_sides_with_rear_drops_correctly(self):
        # Порядок токенов: сначала Справа=Слева, потом Сзади (обратный порядку из старых тестов)
        result = normalize_part_name(
            'Амортизатор Hyundai Tucson 15-20 (Справа=Слева/ Сзади)',
            grammatical_form=GrammaticalFormChoices.MASCULINE,
        )
        self.assertEqual(result, 'Амортизатор Hyundai Tucson 15-20 (задний)')

    def test_unknown_token_kept_verbatim(self):
        # Незнакомый токен не откатывает нормализацию, а сохраняется как есть
        result = normalize_part_name(
            'Стойка Toyota RAV4 00-05 (Справа=Слева/ Сзади/ Sport)',
            grammatical_form=GrammaticalFormChoices.FEMININE,
        )
        self.assertEqual(result, 'Стойка Toyota RAV4 00-05 (задняя / Sport)')


class AutoTradeWarehouseTaskTests(TestCase):
    def test_parse_autotrade_bool_handles_api_values(self):
        truthy_values = [True, 1, '1', 'true', 'yes', 'on']
        falsey_values = [False, 0, None, '0', 'false', 'no', 'off', '']

        for value in truthy_values:
            with self.subTest(value=value):
                self.assertTrue(parse_autotrade_bool(value))

        for value in falsey_values:
            with self.subTest(value=value):
                self.assertFalse(parse_autotrade_bool(value))

    def test_parse_autotrade_bool_rejects_unknown_values(self):
        with self.assertRaisesMessage(ValueError, 'Unsupported AutoTrade boolean value'):
            parse_autotrade_bool('unknown')

    def test_updating_warehouse_updates_returned_warehouses_and_deactivates_missing(self):
        ATWarehouse.objects.create(
            id=1,
            name='Old name',
            legend='OLD',
            for_stocks=True,
            for_realization=True,
            for_delivery=False,
        )
        ATWarehouse.objects.create(
            id=2,
            name='Stale warehouse',
            legend='STL',
            for_stocks=True,
            for_realization=True,
            for_delivery=True,
        )
        ATWarehouse.objects.create(
            id=3,
            name='Inactive warehouse',
            legend='INA',
            for_stocks=False,
            for_realization=False,
            for_delivery=False,
            is_active=False,
        )

        warehouses = {
            '1': {
                'id': '1',
                'name': 'Updated name',
                'legend': 'UPD',
                'for_stocks': '0',
                'for_realization': 'false',
                'for_delivery': '1',
            },
            '4': {
                'id': '4',
                'name': 'New warehouse',
                'legend': 'NEW',
                'for_stocks': 'true',
                'for_realization': 0,
                'for_delivery': None,
            },
        }

        with (
            patch.object(tasks, 'AutoTradeClient', make_autotrade_client(warehouses)),
            patch.object(tasks, 'config', SimpleNamespace(AUTOTRADE_API_TOKEN='token')),
        ):
            tasks.updating_warehouse()

        updated_warehouse = ATWarehouse.objects.get(id=1)
        self.assertEqual(first=updated_warehouse.name, second='Updated name')
        self.assertEqual(first=updated_warehouse.legend, second='UPD')
        self.assertFalse(updated_warehouse.for_stocks)
        self.assertFalse(updated_warehouse.for_realization)
        self.assertTrue(updated_warehouse.for_delivery)
        self.assertTrue(updated_warehouse.is_active)

        stale_warehouse = ATWarehouse.objects.get(id=2)
        self.assertFalse(stale_warehouse.is_active)

        inactive_warehouse = ATWarehouse.objects.get(id=3)
        self.assertFalse(inactive_warehouse.is_active)

        new_warehouse = ATWarehouse.objects.get(id=4)
        self.assertEqual(first=new_warehouse.name, second='New warehouse')
        self.assertTrue(new_warehouse.for_stocks)
        self.assertFalse(new_warehouse.for_realization)
        self.assertFalse(new_warehouse.for_delivery)
        self.assertTrue(new_warehouse.is_active)


class AutoTradeWarehouseETLTests(TestCase):
    def test_warehouse_etl_updates_warehouses_and_lifecycle(self):
        ATWarehouse.objects.create(
            id=1,
            name='Old name',
            legend='OLD',
            for_stocks=True,
            for_realization=True,
            for_delivery=False,
        )
        ATWarehouse.objects.create(
            id=2,
            name='Stale warehouse',
            legend='STL',
            for_stocks=True,
            for_realization=True,
            for_delivery=True,
        )

        warehouses = {
            '1': {
                'id': '1',
                'name': 'Updated name',
                'legend': 'UPD',
                'for_stocks': '0',
                'for_realization': 'false',
                'for_delivery': '1',
            },
            '4': {
                'id': '4',
                'name': 'New warehouse',
                'legend': 'NEW',
                'for_stocks': 'true',
                'for_realization': 0,
                'for_delivery': None,
            },
        }

        with (
            patch.object(etl, 'AutoTradeClient', make_autotrade_client(warehouses)),
            patch.object(etl, 'config', SimpleNamespace(AUTOTRADE_API_TOKEN='token')),
        ):
            result = AutoTradeWarehouseETL().start()

        self.assertEqual(first=result, second={'loaded': 2, 'deactivated': 1})

        etl_run = ETL.objects.get(name=AutoTradeWarehouseETL.__name__)
        self.assertEqual(first=etl_run.status, second=ETLStatus.SUCCESS)
        self.assertEqual(first=etl_run.steps.count(), second=2)

        updated_warehouse = ATWarehouse.objects.get(id=1)
        self.assertEqual(first=updated_warehouse.name, second='Updated name')
        self.assertFalse(updated_warehouse.for_stocks)
        self.assertFalse(updated_warehouse.for_realization)
        self.assertTrue(updated_warehouse.for_delivery)

        stale_warehouse = ATWarehouse.objects.get(id=2)
        self.assertFalse(stale_warehouse.is_active)


class FakeAutoTradeItemsClient:
    last_instance = None

    def __init__(self, auth_key: str):
        self.auth_key = auth_key
        self.calls = []
        self.__class__.last_instance = self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return None

    def getItemsByQuery(self, **params):
        self.calls.append(params)
        vendor_code = params['q'][0]
        return {
            'items': [
                {
                    'id': 100,
                    'inside_id_in': 'VID100',
                    'article': vendor_code,
                    'name': 'Brake pad',
                    'description': 'Front brake pad',
                    'brand_name': 'Akebono',
                    'brand_id': 10,
                    'part_type': 'Колодки',
                    'part_type_id': 20,
                    'country_of_origin': 'Japan',
                    'unit': 'шт',
                    'price': 1500,
                    'discounted': '0',
                    'applicability_exists': '1',
                    'photo': 'https://example.com/main.jpg',
                    'extra_photos': ['https://example.com/extra.jpg'],
                    'stocks': {
                        '1': {
                            'quantity_packed': 2,
                            'quantity_unpacked': 3,
                            'only_with_install': '0',
                        },
                    },
                }
            ]
        }


class FakeAutoTradeAnaloguesClient:
    last_instance = None

    def __init__(self, auth_key: str):
        self.auth_key = auth_key
        self.calls = []
        self.__class__.last_instance = self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return None

    def getReplacesAndCrosses(self, **params):
        self.calls.append(params)
        return {'items': [{'type': 'cross', 'brand_name': 'VMPAUTO', 'article': '8412'}]}


class AutoTradeExcelETLTests(TestCase):
    def test_excel_etl_has_contiguous_flow_steps(self):
        wrapper = AutoTradeExcelETL()

        self.assertEqual(first=[func._flow_step for func in wrapper.flows], second=[1, 2, 3, 4, 5, 6, 7, 8])

    def test_full_excel_etl_has_contiguous_flow_steps(self):
        wrapper = AutoTradeFullExcelETL()

        self.assertEqual(first=[func._flow_step for func in wrapper.flows], second=list(range(1, 20)))

    def test_all_products_api_etl_uses_database_products_and_all_active_warehouses(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        ATWarehouse.objects.create(
            id=2,
            name='Second warehouse',
            legend='SECOND',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )

        wrapper = AutoTradeAllProductsAPIUpdateETL()
        items = wrapper.flow_load_excel(None)

        self.assertEqual(first=[func._flow_step for func in wrapper.flows], second=list(range(1, 20)))
        self.assertEqual(
            first=items,
            second=[
                {
                    'warehouse_ids': [1, 2],
                    'vendor_code': 'A-1',
                    'brand': 'Akebono',
                    'title': 'Brake pad',
                }
            ],
        )

    def test_all_products_api_etl_does_not_use_excel_run_parameters(self):
        self.assertEqual(AutoTradeAllProductsAPIUpdateETL.serialize_run_parameters({}), {})

        wrapper = AutoTradeAllProductsAPIUpdateETL()
        with patch.object(wrapper, 'start', return_value='started') as start:
            result = wrapper.start_with_parameters()

        start.assert_called_once_with()
        self.assertEqual(result, 'started')

    def test_excel_price_stock_update_etl_has_contiguous_flow_steps(self):
        wrapper = AutoTradeExcelPriceStockUpdateETL()

        self.assertEqual(first=[func._flow_step for func in wrapper.flows], second=[1, 2, 3, 4])

    def test_analogues_api_etl_has_contiguous_flow_steps(self):
        wrapper = AutoTradeAnaloguesAPIETL()

        self.assertEqual(first=[func._flow_step for func in wrapper.flows], second=[1, 2])

    def test_full_excel_etl_serializes_update_flags_for_repeat(self):
        private_storage = FakePrivateStorage()
        uploaded_file = SimpleNamespace(name='autotrade.xlsx')
        warehouse = SimpleNamespace(pk=1)

        with patch.object(etl, 'storages', {'private': private_storage}):
            result = AutoTradeFullExcelETL.serialize_run_parameters(
                {
                    'file': uploaded_file,
                    'warehouse': warehouse,
                    'update_all_products': True,
                    'update_all_properties': True,
                    'update_all_applicability': True,
                }
            )

        self.assertTrue(result['file_storage_name'].startswith('etl/autotrade/'))
        self.assertEqual(first=result['warehouse_id'], second=1)
        self.assertTrue(result['update_all_products'])
        self.assertTrue(result['update_all_properties'])
        self.assertTrue(result['update_all_applicability'])
        self.assertEqual(first=private_storage.saved_content, second=uploaded_file)

    def test_image_url_collection_preserves_original_urls(self):
        item = {
            'photo': 'https://static.autotrade.su/nomenclature/wm/b/86/8616c00629.jpg',
            'extra_photos': ['https://static.autotrade.su/nomenclature/wm/c/10/1016c00629.jpg'],
        }

        self.assertEqual(
            first=etl.collect_image_urls(item),
            second=[
                'https://static.autotrade.su/nomenclature/wm/b/86/8616c00629.jpg',
                'https://static.autotrade.su/nomenclature/wm/c/10/1016c00629.jpg',
            ],
        )

    def test_data_saturation_uses_current_client_call_shape(self):
        wrapper = AutoTradeExcelETL()

        with (
            patch.object(etl, 'AutoTradeClient', FakeAutoTradeItemsClient),
            patch.object(etl, 'config', SimpleNamespace(AUTOTRADE_API_TOKEN='token')),
        ):
            result = wrapper.flow_data_saturation(
                [
                    {
                        'warehouse_id': 1,
                        'warehouse_ids': [1, 2],
                        'vendor_code': 'A-1',
                        'brand': 'Akebono',
                        'title': 'Brake pad',
                    }
                ]
            )

        self.assertEqual(first=len(result), second=1)
        self.assertEqual(first=result[0]['brand_name'], second='Akebono')
        self.assertEqual(
            first=FakeAutoTradeItemsClient.last_instance.calls,
            second=[
                {
                    'q': ['A-1'],
                    'storages': [1, 2],
                    'with_stocks_and_prices': 1,
                    'strict': 1,
                    'replace': 0,
                    'cross': 0,
                    'discount': 0,
                    'related': 0,
                }
            ],
        )

    def test_excel_etl_skips_loaded_parts_by_brand_and_normalized_vendor_code(self):
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='ST-290-0002',
        )
        items = [
            {'vendor_code': 'ST-290-0002', 'brand': 'Akebono'},
            {'vendor_code': 'ST 290-0002', 'brand': 'Akebono'},
            {'vendor_code': 'ST2900002', 'brand': 'Akebono'},
        ]

        wrapper = AutoTradeExcelETL()

        self.assertEqual(first=wrapper.flow_skipping_loaded([dict(item) for item in items]), second=[])

        wrapper.update_all_products = True
        result = wrapper.flow_skipping_loaded([dict(item) for item in items])

        self.assertEqual(first=len(result), second=3)
        self.assertTrue(all(item['_is_existing_part'] for item in result))
        self.assertEqual(first={item['_existing_part_id'] for item in result}, second={part.id})

    def test_related_transformation_uses_current_model_fields(self):
        wrapper = AutoTradeExcelETL()
        items = [
            {
                'brand_name': 'Akebono',
                'brand_id': 10,
                'part_type': 'Колодки',
                'part_type_id': 20,
                'country_of_origin': 'Japan',
                'unit': 'шт',
            }
        ]

        result = wrapper.flow_related_transformation(items)

        self.assertEqual(first=result[0]['brand_id'], second=10)
        self.assertEqual(first=result[0]['part_type_id'], second=20)
        self.assertEqual(first=ATBrand.objects.get(id=10).name, second='Akebono')
        self.assertEqual(first=ATPartType.objects.get(id=20).name, second='Колодки')
        self.assertEqual(first=ATCountry.objects.get(id=result[0]['country_of_origin_id']).name, second='Japan')
        self.assertEqual(first=ATUnit.objects.get(id=result[0]['unit_id']).name, second='шт')

    def test_excel_etl_saves_parts_and_stocks_to_supplier_models(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        wrapper = AutoTradeExcelETL()
        wrapper.warehouse_id = 1
        items = [
            {
                'id': 100,
                'inside_id_in': 'VID100',
                'vendor_code': 'A-1',
                'name': 'Brake pad',
                'description': 'Front brake pad',
                'brand_name': 'Akebono',
                'brand_id': 10,
                'part_type': 'Колодки',
                'part_type_id': 20,
                'country_of_origin': 'Japan',
                'unit': 'шт',
                'price': 1500,
                'discounted': '0',
                'applicability_exists': '1',
                'photo': 'https://example.com/main.jpg',
                'extra_photos': ['https://example.com/extra.jpg'],
                'stocks': {
                    '1': {
                        'quantity_packed': 2,
                        'quantity_unpacked': 3,
                        'delivery_period': 2,
                        'in_way': '1',
                        'only_with_install': '0',
                    },
                },
            }
        ]

        items = wrapper.flow_related_transformation(items)
        wrapper.flow_save_product(items)
        wrapper.flow_save_availability(items)

        part = ATPart.objects.get(id=100)
        self.assertEqual(first=part.vendor_id, second='VID100')
        self.assertEqual(first=part.vendor_code, second='A-1')
        self.assertEqual(first=part.name, second='Brake pad')
        self.assertEqual(
            first=part.image_urls,
            second=['https://example.com/main.jpg', 'https://example.com/extra.jpg'],
        )
        self.assertTrue(part.applicability_exists)

        stock = ATStock.objects.get(part=part, warehouse_id=1)
        self.assertEqual(first=stock.whole_price, second=1500)
        self.assertEqual(first=stock.quantity_packed, second=2)
        self.assertEqual(first=stock.quantity_unpacked, second=3)
        self.assertEqual(first=stock.delivery_period, second=2)
        self.assertTrue(stock.in_way)

    def test_excel_etl_publishes_current_unlinked_parts(self):
        wrapper = AutoTradeExcelETL()
        queryset = MagicMock()
        publishable = queryset.filter.return_value
        publish_stats = PublishStats(processed=2, published=2, products_created=2)

        with (
            patch.object(etl, 'get_publishable_parts_queryset', return_value=queryset),
            patch.object(etl, 'publish_autotrade_parts', return_value=publish_stats) as publish,
        ):
            result = wrapper.flow_publish_to_catalog([{'id': 10}, {'id': 20}])

        queryset.filter.assert_called_once_with(id__in=[10, 20], product__isnull=True)
        publish.assert_called_once_with(publishable)
        self.assertEqual(result['products_created'], 2)

    def test_excel_price_stock_update_updates_existing_parts_without_api(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        brand = ATBrand.objects.create(id=10, name='Akebono')
        other_brand = ATBrand.objects.create(id=11, name='Other')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        other_part = ATPart.objects.create(
            id=101,
            brand=other_brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Other brake pad',
            vendor_id='VID101',
            vendor_code='A-1',
        )

        with TemporaryDirectory() as tmpdir:
            file_path = f'{tmpdir}/autotrade.xlsx'
            pd.DataFrame(
                [
                    {
                        'Артикул': 'A-1',
                        'ТМЦ': 'Brake pad',
                        'Бренд': 'Akebono',
                        'Цена (RUB)': 1500,
                        'Локация': 'A1',
                    },
                    {
                        'Артикул': 'A 1',
                        'ТМЦ': 'Brake pad',
                        'Бренд': 'Akebono',
                        'Цена (RUB)': 1500,
                        'Локация': 'A2',
                    },
                    {
                        'Артикул': 'MISSING',
                        'ТМЦ': 'Missing part',
                        'Бренд': 'Akebono',
                        'Цена (RUB)': 2500,
                        'Локация': 'B1',
                    },
                ]
            ).to_excel(file_path, index=False)

            with patch.object(etl, 'AutoTradeClient', side_effect=AssertionError('API should not be called')):
                AutoTradeExcelPriceStockUpdateETL().start(file_path=file_path, warehouse_id=1)

        part.refresh_from_db()
        other_part.refresh_from_db()
        stock = ATStock.objects.get(part=part, warehouse_id=1)

        self.assertEqual(first=stock.whole_price, second=1500)
        self.assertEqual(first=stock.quantity_packed, second=0)
        self.assertEqual(first=stock.quantity_unpacked, second=2)
        self.assertEqual(first=ATStock.objects.count(), second=1)
        self.assertEqual(
            first=ETL.objects.get(name=AutoTradeExcelPriceStockUpdateETL.__name__).status, second=ETLStatus.SUCCESS
        )

    def test_save_parts_skips_invalid_part_without_truncating_values(self):
        long_vendor_code = 'A' * (ATPart._meta.get_field('vendor_code').max_length + 1)
        long_name = 'Brake pad ' * 40
        items = [
            {
                'id': 100,
                'inside_id_in': 'VID100',
                'vendor_code': long_vendor_code,
                'name': long_name,
                'brand_id': 10,
                'part_type_id': 20,
                'country_of_origin_id': 1,
                'unit_id': 1,
                'price': 1500,
            }
        ]

        result = etl.save_autotrade_parts(items, AutoTradeExcelETL().logger)

        self.assertEqual(first=result, second={'saved': 0, 'skipped': 1})
        self.assertFalse(ATPart.objects.exists())
        self.assertEqual(first=items[0]['vendor_code'], second=long_vendor_code)
        self.assertEqual(first=items[0]['name'], second=long_name)

    def test_save_stocks_skips_missing_part_without_integrity_error(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        items = [
            {
                'id': 566247102,
                'whole_price': 1500,
                'stocks': {
                    '1': {
                        'quantity_packed': 2,
                        'quantity_unpacked': 3,
                        'only_with_install': '0',
                    },
                },
            }
        ]

        with self.assertLogs(AutoTradeExcelETL.__name__, level='WARNING') as logs:
            result = etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger)

        self.assertEqual(first=result, second={'saved': 0, 'skipped': 1})
        self.assertFalse(ATStock.objects.exists())
        self.assertIn('566247102', '\n'.join(logs.output))

    def test_save_stocks_creates_zero_stock_for_selected_warehouse_without_api_stock(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        items = [
            {
                'id': 100,
                'whole_price': 1500,
                'stocks': {},
            }
        ]

        result = etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger, warehouse_id=1)

        self.assertEqual(first=result, second={'saved': 1, 'skipped': 0})
        stock = ATStock.objects.get(part=part, warehouse_id=1)
        self.assertEqual(first=stock.whole_price, second=1500)
        self.assertEqual(first=stock.quantity_packed, second=0)
        self.assertEqual(first=stock.quantity_unpacked, second=0)

    def test_save_stocks_turns_only_with_install_into_zero_stock_for_selected_warehouse(self):
        ATWarehouse.objects.create(
            id=1,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        items = [
            {
                'id': 100,
                'whole_price': 1500,
                'stocks': {
                    '1': {
                        'quantity_packed': 2,
                        'quantity_unpacked': 3,
                        'only_with_install': '1',
                    },
                },
            }
        ]

        result = etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger, warehouse_id=1)

        self.assertEqual(first=result, second={'saved': 1, 'skipped': 0})
        stock = ATStock.objects.get(part=part, warehouse_id=1)
        self.assertEqual(first=stock.whole_price, second=1500)
        self.assertEqual(first=stock.quantity_packed, second=0)
        self.assertEqual(first=stock.quantity_unpacked, second=0)

        stock.quantity_unpacked = 5
        stock.save(update_fields=['quantity_unpacked'])
        etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger, confirmed_warehouse_ids=[1])
        stock.refresh_from_db()
        self.assertEqual(stock.quantity_unpacked, 0)
        other = ATWarehouse.objects.create(id=2, name='Outside scope', legend='OTHER')
        other_stock = ATStock.objects.create(
            part=part, warehouse=other, whole_price=1500, quantity_packed=0, quantity_unpacked=9
        )
        stock.quantity_unpacked = 5
        stock.save(update_fields=['quantity_unpacked'])
        etl.save_autotrade_stocks(
            [{'id': part.id, 'whole_price': 1500, 'stocks': {}}],
            AutoTradeExcelETL().logger,
            confirmed_warehouse_ids=[1],
        )
        stock.refresh_from_db()
        other_stock.refresh_from_db()
        self.assertEqual(stock.quantity_unpacked, 0)
        self.assertEqual(other_stock.quantity_unpacked, 9)
        with self.assertRaisesRegex(ValueError, 'корректного снимка'):
            etl.save_autotrade_stocks([{'id': part.id}], AutoTradeExcelETL().logger, confirmed_warehouse_ids=[2])
        other_stock.refresh_from_db()
        self.assertEqual(other_stock.quantity_unpacked, 9)

    def test_save_stocks_syncs_linked_catalog_stock(self):
        user = User.objects.create_user(
            username='at-stock-sync',
            email='at-stock-sync@example.com',
            phone='+79990000901',
        )
        seller = Seller.objects.create(
            owner=user,
            name='AutoTrade Stock Sync Seller',
            slug='autotrade-stock-sync-seller',
            inn='3234567892',
            kpp='323456789',
            ogrn='3234567890125',
        )
        country = GeoCountry.objects.create(name='Россия', iso_code='RU')
        district = GeoDistrict.objects.create(name='УФО')
        geo_region = GeoRegion.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        city = City.objects.create(
            region=geo_region,
            name='Екатеринбург',
            slug='ekaterinburg',
            location=Point(x=60.5975, y=56.8389, srid=4326),
        )
        branch = SellerBranch.objects.create(city=city, seller=seller)
        warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='AutoTrade Stock Sync Warehouse',
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='autotrade',
            address='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=4326),
        )
        catalog_brand = CatalogBrand.objects.create(name='Akebono', slug='akebono')
        category = Category.add_root(name='Тормозная система', slug='brakes')
        catalog_part_type = CatalogPartType.objects.create(
            category=category,
            name='Колодки',
            slug='brake-pads',
        )
        product = Product.objects.create(
            seller=seller,
            brand=catalog_brand,
            category=category,
            part_type=catalog_part_type,
            sku='A-1',
            oem='',
            name='Brake pad',
            slug='brake-pad',
        )
        ProductStock.objects.create(
            product=product,
            warehouse=warehouse,
            qty=1,
            reserved_qty=1,
            price=10,
            wholesale_price=5,
        )
        at_warehouse = ATWarehouse.objects.create(
            id=1,
            warehouse=warehouse,
            name='Main warehouse',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        brand = ATBrand.objects.create(id=10, name='Akebono', brand=catalog_brand)
        part_type = ATPartType.objects.create(id=20, name='Колодки', part_type=catalog_part_type)
        country_of_origin = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country_of_origin,
            unit=unit,
            product=product,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        items = [
            {
                'id': part.id,
                'whole_price': 2000,
                'stocks': {
                    str(at_warehouse.id): {
                        'quantity_packed': 7,
                        'quantity_unpacked': 4,
                        'only_with_install': '0',
                    },
                },
            }
        ]

        result = etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger)

        self.assertEqual(first=result, second={'saved': 1, 'skipped': 0})
        stock = ATStock.objects.get(part=part, warehouse=at_warehouse)
        self.assertEqual(first=stock.whole_price, second=2000)
        catalog_stock = ProductStock.objects.get(product=product, warehouse=warehouse)
        self.assertEqual(first=catalog_stock.qty, second=4)
        self.assertEqual(first=catalog_stock.reserved_qty, second=1)
        self.assertEqual(first=catalog_stock.wholesale_price, second=2000)
        self.assertEqual(first=catalog_stock.price, second=calc_price(2000).price)

    def test_save_stocks_skips_missing_warehouse_without_integrity_error(self):
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        items = [
            {
                'id': 100,
                'whole_price': 1500,
                'stocks': {
                    '999': {
                        'quantity_packed': 2,
                        'quantity_unpacked': 3,
                        'only_with_install': '0',
                    },
                },
            }
        ]

        with self.assertLogs(AutoTradeExcelETL.__name__, level='WARNING') as logs:
            result = etl.save_autotrade_stocks(items, AutoTradeExcelETL().logger)

        self.assertEqual(first=result, second={'saved': 0, 'skipped': 1})
        self.assertFalse(ATStock.objects.exists())
        self.assertIn('999', '\n'.join(logs.output))

    def test_save_stocks_writes_large_input_in_batches(self):
        warehouses = ATWarehouse.objects.bulk_create(
            [
                ATWarehouse(
                    id=warehouse_id,
                    name=f'Warehouse {warehouse_id}',
                    legend=f'W{warehouse_id}',
                    for_stocks=True,
                    for_realization=False,
                    for_delivery=True,
                )
                for warehouse_id in range(1, 1002)
            ]
        )
        part = ATPart.objects.create(
            id=100,
            brand=ATBrand.objects.create(id=10, name='Akebono'),
            part_type=ATPartType.objects.create(id=20, name='Колодки'),
            country_of_origin=ATCountry.objects.create(name='Japan'),
            unit=ATUnit.objects.create(name='шт'),
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
        )
        item = {
            'id': part.id,
            'whole_price': 1500,
            'stocks': {str(warehouse.id): {'quantity_unpacked': 3} for warehouse in warehouses},
        }

        with patch.object(ATStock.objects, 'bulk_create', wraps=ATStock.objects.bulk_create) as bulk_create:
            result = etl.save_autotrade_stocks([item], AutoTradeExcelETL().logger)

        self.assertEqual(result, {'saved': 1001, 'skipped': 0})
        self.assertEqual(bulk_create.call_count, 2)

    def test_availability_update_does_not_overwrite_card_fields(self):
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
            applicability_exists=True,
        )
        items = [
            {
                'id': part.id,
                'name': 'Changed name',
                'price': 1500,
                'applicability_exists': '0',
            }
        ]

        ATWarehouse.objects.create(id=1, name='Основной')
        items[0]['stocks'] = {'1': {'price': 1500, 'quantity_unpacked': 3}}
        with patch('suppliers.autotrade.etl.AutoTradeClient') as client:
            client.return_value.__enter__.return_value.getStocksAndPrices.return_value = {'items': items}
            wrapper = AutoTradeAvailabilityUpdateETL()
            result = wrapper.flow_data_saturation(wrapper.flow_load([part]))

        part.refresh_from_db()
        self.assertEqual(result['processed'], 1)
        self.assertEqual(part.name, 'Brake pad')
        self.assertTrue(part.applicability_exists)
        self.assertEqual(ATStock.objects.get(part=part).quantity_unpacked, 3)
        self.assertEqual(ATPartType.objects.get(pk=part_type.pk).name, 'Колодки')
        self.assertEqual(ATPartType.objects.count(), 1)

    def test_availability_update_stops_on_api_error(self):
        ATWarehouse.objects.create(id=1, name='Основной')
        part = SimpleNamespace(id=100, vendor_code='A-1', brand=SimpleNamespace(name='Akebono'), brand_id=10)

        with patch('suppliers.autotrade.etl.AutoTradeClient') as client:
            client.return_value.__enter__.return_value.getStocksAndPrices.side_effect = AutoTradeAPIError('failed')

            with self.assertRaisesRegex(AutoTradeAPIError, 'failed'):
                AutoTradeAvailabilityUpdateETL().flow_data_saturation({'batches': [[part]], 'total': 1})


class AutoTradeAnaloguesAPIETLTests(TestCase):
    def test_data_saturation_saves_relations_immediately(self):
        hosu = ATBrand.objects.create(id=1497, name='HOSU')
        vmpauto = ATBrand.objects.create(id=1459, name='VMPAUTO')
        part_type = ATPartType.objects.create(id=1647, name='ГСМ НЕ ЧЕСТНЫЙ ЗНАК')
        country = ATCountry.objects.create(name='Россия')
        unit = ATUnit.objects.create(name='шт')
        source = ATPart.objects.create(
            id=488761102,
            brand=hosu,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Очиститель тормозов HOSU',
            vendor_id='##AH4P102',
            vendor_code='HSLM0001',
        )
        cross = ATPart.objects.create(
            id=404406102,
            brand=vmpauto,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Очиститель тормозов VMPAUTO',
            vendor_id='##8O1I102',
            vendor_code='8412',
        )
        wrapper = AutoTradeAnaloguesAPIETL()

        with (
            patch.object(etl, 'AutoTradeClient', FakeAutoTradeAnaloguesClient),
            patch.object(etl, 'config', SimpleNamespace(AUTOTRADE_API_TOKEN='token')),
        ):
            result = wrapper.flow_data_saturation([source])

        self.assertEqual(first=result['relation_pairs'], second=1)
        self.assertTrue(
            ATPartRelation.objects.filter(
                from_part=source,
                to_part=cross,
                relation_type=ATPartRelationTypeChoices.CROSS,
            ).exists()
        )

    def test_save_analogues_splits_relation_types(self):
        hosu = ATBrand.objects.create(id=1497, name='HOSU')
        sat = ATBrand.objects.create(id=2000, name='SAT')
        vmpauto = ATBrand.objects.create(id=1459, name='VMPAUTO')
        part_type = ATPartType.objects.create(id=1647, name='ГСМ НЕ ЧЕСТНЫЙ ЗНАК')
        country = ATCountry.objects.create(name='Россия')
        unit = ATUnit.objects.create(name='шт')
        source = ATPart.objects.create(
            id=488761102,
            brand=hosu,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Очиститель тормозов HOSU',
            vendor_id='##AH4P102',
            vendor_code='HSLM0001',
        )
        related = ATPart.objects.create(
            id=21588,
            brand=sat,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Диск тормозной SAT',
            vendor_id='##SAT102',
            vendor_code='ST-43512-26090',
        )
        cross = ATPart.objects.create(
            id=404406102,
            brand=vmpauto,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Очиститель тормозов VMPAUTO',
            vendor_id='##8O1I102',
            vendor_code='8412',
        )
        replace = ATPart.objects.create(
            id=404406103,
            brand=vmpauto,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Очиститель тормозов VMPAUTO замена',
            vendor_id='##8O1I103',
            vendor_code='8413',
        )

        result = AutoTradeAnaloguesAPIETL().flow_save_analogues(
            [
                {
                    'part_id': source.id,
                    'raw_analogues': [
                        {'type': '', 'brand_name': 'HOSU', 'article': 'HSLM0001'},
                        {'type': 'related', 'brand_name': 'SAT', 'article': 'ST-43512-26090'},
                        {'type': 'cross', 'brand_name': 'VMPAUTO', 'article': '8412'},
                        {'type': 'replace', 'brand_name': 'VMPAUTO', 'article': '8413'},
                    ],
                }
            ]
        )

        self.assertEqual(first=result['relation_pairs'], second=3)
        self.assertEqual(first=result['analogue_pairs'], second=2)
        self.assertEqual(first=result['related_pairs'], second=1)
        self.assertCountEqual(
            list(ATPartRelation.objects.filter(from_part=source).values_list('relation_type', 'to_part_id')),
            [
                (ATPartRelationTypeChoices.CROSS, cross.id),
                (ATPartRelationTypeChoices.REPLACE, replace.id),
                (ATPartRelationTypeChoices.RELATED, related.id),
            ],
        )


class AutoTradeApplicabilityAPIETLTests(TestCase):
    def test_applicability_etl_saves_supplier_vehicle_models_and_links(self):
        brand = ATBrand.objects.create(id=10, name='Akebono')
        part_type = ATPartType.objects.create(id=20, name='Колодки')
        country = ATCountry.objects.create(name='Japan')
        unit = ATUnit.objects.create(name='шт')
        part = ATPart.objects.create(
            id=100,
            brand=brand,
            part_type=part_type,
            country_of_origin=country,
            unit=unit,
            name='Brake pad',
            vendor_id='VID100',
            vendor_code='A-1',
            applicability_exists=True,
        )
        items = [
            {
                'part_id': part.id,
                'applicability_items': [
                    {
                        'id': 500,
                        'extra_name': 'Honda CR-V I',
                        'mark_id': 1,
                        'mark_name': 'Honda',
                        'model_id': 2,
                        'model_name': 'CR-V',
                        'body_type_id': 3,
                        'body_type_name': 'SUV',
                        'generation': 'I',
                        'restyling': '',
                        'year_from': 1995,
                        'year_to': 2001,
                        'photos': ['https://example.com/crv.jpg', 'https://example.com/crv.jpg'],
                    }
                ],
            }
        ]
        wrapper = AutoTradeApplicabilityAPIETL()

        items = wrapper.flow_save_related_fields(items)
        items = wrapper.flow_save_automobile(items)
        wrapper.flow_save_applicability(items)

        self.assertEqual(first=ATMark.objects.get(id=1).name, second='Honda')
        self.assertEqual(first=ATModel.objects.get(id=2).name, second='CR-V')
        self.assertEqual(first=ATBodyType.objects.get(id=3).name, second='SUV')

        car = ATCar.objects.get(id=500)
        self.assertEqual(first=car.extra_name, second='Honda CR-V I')
        self.assertEqual(first=car.photos, second=['https://example.com/crv.jpg'])
        self.assertQuerySetEqual(
            qs=part.applicability.values_list('id', flat=True),
            values=[500],
        )


class AutoTradeImagesTests(SimpleTestCase):
    def test_download_images_requests_watermark_free_url(self):
        watermarked_url = 'https://static.autotrade.su/nomenclature/wm/b/86/8616c00629.jpg'
        clean_url = 'https://static.autotrade.su/nomenclature/b/86/8616c00629.jpg'
        client = FakeImageClient({clean_url: make_image_bytes()})

        images = download_images(http_client=client, image_urls=[watermarked_url])

        self.assertEqual(first=client.requested_urls, second=[clean_url])
        self.assertEqual(first=images[0].url, second=clean_url)


class AutoTradeCatalogPublisherTests(TestCase):
    def setUp(self):
        self.media_dir = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_dir.name)
        self.settings_override.enable()

        self.user = User.objects.create_user(
            username='at-publisher',
            email='at-publisher@example.com',
            phone='+79990000116',
        )
        self.seller = Seller.objects.create(
            owner=self.user,
            name='AutoTrade Seller',
            slug='autotrade-seller',
            inn='3234567892',
            kpp='323456789',
            ogrn='3234567890125',
        )

        country = GeoCountry.objects.create(name='Россия', iso_code='RU')
        district = GeoDistrict.objects.create(name='УФО')
        geo_region = GeoRegion.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        city = City.objects.create(
            region=geo_region,
            name='Екатеринбург',
            slug='ekaterinburg',
            location=Point(x=60.5975, y=56.8389, srid=4326),
        )
        branch = SellerBranch.objects.create(city=city, seller=self.seller)
        self.warehouse = Warehouse.objects.create(
            city=branch.city,
            seller_branch=branch,
            name='AutoTrade Warehouse',
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='autotrade',
            address='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=4326),
        )

        self.catalog_brand = CatalogBrand.objects.create(name='Akebono', slug='akebono')
        self.category = Category.add_root(name='Тормозная система', slug='brakes')
        self.catalog_part_type = CatalogPartType.objects.create(
            category=self.category,
            name='Колодки',
            slug='brake-pads',
        )
        self.catalog_unit = CatalogUnit.objects.create(name='Штука', symbol='шт')
        self.attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Материал',
            data_type='string',
            is_global=True,
        )
        self.country_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Страна',
            data_type='enum',
            is_global=True,
            is_filterable=True,
        )
        self.japan_choice = AttributeChoice.objects.create(attribute=self.country_attribute, value='Япония')
        self.condition_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Состояние',
            data_type='enum',
            is_global=True,
            is_filterable=True,
        )
        self.new_condition_choice = AttributeChoice.objects.create(
            attribute=self.condition_attribute,
            value='Новое',
        )

        self.at_warehouse = ATWarehouse.objects.create(
            id=1,
            warehouse=self.warehouse,
            name='AutoTrade Main',
            legend='MAIN',
            for_stocks=True,
            for_realization=False,
            for_delivery=True,
        )
        at_brand = ATBrand.objects.create(id=10, name='Akebono', brand=self.catalog_brand)
        at_part_type = ATPartType.objects.create(id=20, name='Колодки', part_type=self.catalog_part_type)
        at_unit = ATUnit.objects.create(name='шт', unit=self.catalog_unit)
        at_country = ATCountry.objects.create(name='ЯПОНИЯ')
        self.part = ATPart.objects.create(
            id=100,
            brand=at_brand,
            part_type=at_part_type,
            country_of_origin=at_country,
            unit=at_unit,
            name='Колодки тормозные Akebono',
            vendor_id='VID100',
            vendor_code='A-1',
            description='Front brake pad',
            image_urls=['https://img.example.com/a-1.jpg'],
        )
        ATStock.objects.create(
            part=self.part,
            warehouse=self.at_warehouse,
            whole_price=1000,
            quantity_packed=1,
            quantity_unpacked=2,
        )
        property_key = ATPropertyKey.objects.create(name='Материал', attribute=self.attribute)
        ATProperty.objects.create(part=self.part, key=property_key, value='Керамика')

        vehicle_region = Region.objects.create(code='jp', name='Japan')
        vehicle_body_type = BodyType.objects.create(name='SUV')
        vehicle_mark = Mark.objects.create(name='Honda', slug='honda')
        vehicle_model = Model.objects.create(mark=vehicle_mark, name='CR-V', slug='cr-v')
        vehicle_generation = Generation.objects.create(model=vehicle_model, name='I', slug='i', number=1)
        stage = GenerationStage.objects.create(
            generation=vehicle_generation,
            region=vehicle_region,
            from_year=1995,
            to_year=2001,
        )
        vehicle_body = Body.objects.create(
            generation=vehicle_generation,
            body_type=vehicle_body_type,
            code='RD1',
            slug='rd1',
        )
        engine = Engine.objects.create(code='B20B', slug='b20b')
        Modification.objects.create(stage=stage, body=vehicle_body, engine=engine)

        at_mark = ATMark.objects.create(id=1, name='Honda', vehicle_mark=vehicle_mark)
        at_model = ATModel.objects.create(id=2, mark=at_mark, name='CR-V', vehicle_model=vehicle_model)
        at_body_type = ATBodyType.objects.create(id=3, name='SUV', body_type=vehicle_body_type)
        at_car = ATCar.objects.create(
            id=500,
            mark=at_mark,
            model=at_model,
            body_type=at_body_type,
            vehicle_generation=vehicle_generation,
            vehicle_body=vehicle_body,
            extra_name='Honda CR-V I',
            generation='I',
            year_from=1995,
            year_to=2001,
        )
        self.part.applicability.add(at_car)

    def tearDown(self):
        self.settings_override.disable()
        self.media_dir.cleanup()

    def test_sync_product_analogues_keeps_relation_type_and_related_one_way(self):
        source_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='A-1',
            oem='',
            name='Source product',
            slug='source-product',
        )
        cross_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='CROSS-1',
            oem='',
            name='Cross product',
            slug='cross-product',
        )
        replace_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='REPLACE-1',
            oem='',
            name='Replace product',
            slug='replace-product',
        )
        related_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='RELATED-1',
            oem='',
            name='Related product',
            slug='related-product',
        )
        stale_related_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='RELATED-OLD',
            oem='',
            name='Old related product',
            slug='old-related-product',
        )
        stale_cross_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='CROSS-OLD',
            oem='',
            name='Old cross product',
            slug='old-cross-product',
        )
        self.part.product = source_product
        self.part.save(update_fields=['product', 'updated_at'])

        cross_part = ATPart.objects.create(
            id=101,
            brand=self.part.brand,
            part_type=self.part.part_type,
            country_of_origin=self.part.country_of_origin,
            unit=self.part.unit,
            name='Cross part',
            vendor_id='VID101',
            vendor_code='CROSS-1',
            product=cross_product,
        )
        replace_part = ATPart.objects.create(
            id=102,
            brand=self.part.brand,
            part_type=self.part.part_type,
            country_of_origin=self.part.country_of_origin,
            unit=self.part.unit,
            name='Replace part',
            vendor_id='VID102',
            vendor_code='REPLACE-1',
            product=replace_product,
        )
        related_part = ATPart.objects.create(
            id=103,
            brand=self.part.brand,
            part_type=self.part.part_type,
            country_of_origin=self.part.country_of_origin,
            unit=self.part.unit,
            name='Related part',
            vendor_id='VID103',
            vendor_code='RELATED-1',
            product=related_product,
        )
        ATPartRelation.objects.create(
            from_part=self.part,
            to_part=cross_part,
            relation_type=ATPartRelationTypeChoices.CROSS,
        )
        ATPartRelation.objects.create(
            from_part=self.part,
            to_part=replace_part,
            relation_type=ATPartRelationTypeChoices.REPLACE,
        )
        ATPartRelation.objects.create(
            from_part=self.part,
            to_part=related_part,
            relation_type=ATPartRelationTypeChoices.RELATED,
        )

        def create_stale_relations():
            ProductAnalogue.objects.create(
                product=source_product,
                analogue=stale_related_product,
                source='autotrade',
                relation_type=ProductRelationTypeChoices.RELATED,
            )
            ProductAnalogue.objects.create(
                product=stale_cross_product,
                analogue=source_product,
                source='autotrade',
                relation_type=ProductRelationTypeChoices.CROSS,
            )

        create_stale_relations()
        sync_autotrade_product_analogues([self.part], delete_incoming=False)

        self.assertTrue(
            ProductAnalogue.objects.filter(
                product=stale_cross_product,
                analogue=source_product,
                relation_type=ProductRelationTypeChoices.CROSS,
            ).exists()
        )

        ProductAnalogue.objects.all().delete()
        create_stale_relations()
        created = sync_autotrade_product_analogues([self.part])

        self.assertEqual(first=created, second=5)
        self.assertCountEqual(
            list(ProductAnalogue.objects.values_list('product_id', 'analogue_id', 'relation_type')),
            [
                (source_product.id, cross_product.id, ProductRelationTypeChoices.CROSS),
                (cross_product.id, source_product.id, ProductRelationTypeChoices.CROSS),
                (source_product.id, replace_product.id, ProductRelationTypeChoices.REPLACE),
                (replace_product.id, source_product.id, ProductRelationTypeChoices.REPLACE),
                (source_product.id, related_product.id, ProductRelationTypeChoices.RELATED),
                (source_product.id, stale_related_product.id, ProductRelationTypeChoices.RELATED),
            ],
        )

    def test_vehicle_matching_requires_entire_generation_period(self):
        from suppliers.autotrade.publisher import link_autotrade_vehicles

        source = ATCar.objects.get(pk=500)
        source.vehicle_generation = None
        source.vehicle_body = None
        source.save(update_fields=['vehicle_generation', 'vehicle_body'])
        source.year_from = 1998
        source.save(update_fields=['year_from'])
        self.assertEqual(link_autotrade_vehicles()['cars_linked'], 0)
        source.refresh_from_db()
        self.assertIsNone(source.vehicle_generation_id)

        source.year_from = 1995
        source.save(update_fields=['year_from'])
        self.assertEqual(link_autotrade_vehicles()['cars_linked'], 1)
        source.refresh_from_db()
        self.assertEqual(source.vehicle_generation.name, 'I')

    def test_publish_autotrade_part_creates_catalog_product_stock_and_pictures(self):
        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.skipped, second=0)
        self.assertEqual(first=stats.products_created, second=1)
        self.assertEqual(first=stats.attributes_updated, second=2)
        self.assertEqual(first=stats.fitments_updated, second=1)

        self.part.refresh_from_db()
        product = Product.objects.get(id=self.part.product_id)
        product.full_clean()

        self.assertEqual(first=product.seller, second=self.seller)
        self.assertEqual(first=product.sku, second='A-1')
        self.assertEqual(first=product.sku_normalized, second='A1')
        self.assertEqual(first=product.oem, second='')
        self.assertEqual(first=product.brand, second=self.catalog_brand)
        self.assertEqual(first=product.category, second=self.category)
        self.assertEqual(first=product.part_type, second=self.catalog_part_type)
        self.assertTrue(product.is_original)
        self.assertFalse(product.is_discounted)

        stock = ProductStock.objects.get(product=product, warehouse=self.warehouse)
        self.assertEqual(first=stock.qty, second=2)
        self.assertEqual(first=stock.wholesale_price, second=1000)
        self.assertEqual(first=stock.price, second=calc_price(1000).price)

        self.assertEqual(first=product.pictures.count(), second=1)
        self.assertEqual(first=product.pictures.get().source, second='autotrade')
        material = ProductAttributeValue.objects.get(product=product, attribute=self.attribute)
        self.assertEqual(first=material.value_string, second='Керамика')
        condition = ProductAttributeValue.objects.get(product=product, attribute=self.condition_attribute)
        self.assertEqual(first=condition.value_choice, second=self.new_condition_choice)
        self.assertFalse(
            ProductAttributeValue.objects.filter(product=product, attribute=self.country_attribute).exists()
        )
        self.assertTrue(ProductVehicleFitment.objects.filter(product=product, sources__source='autotrade').exists())

    def test_supplier_repricing_retains_only_valid_discount_and_preserves_reserves(self):
        from suppliers.common.stocks import upsert_supplier_stocks

        self.part.image_urls = []
        self.part.save(update_fields=['image_urls', 'updated_at'])
        publish_autotrade_parts([self.part], http_client=FakeImageClient({}))
        self.part.refresh_from_db()
        stock = ProductStock.objects.get(product_id=self.part.product_id, warehouse=self.warehouse)
        for new_price, expected_old in [(1500, 2000), (2000, None), (2500, None)]:
            with self.subTest(new_price=new_price):
                stock.price = 1000
                stock.old_price = 2000
                stock.reserved_qty = 1
                stock.save()
                upsert_supplier_stocks(
                    [
                        ProductStock(
                            product_id=stock.product_id,
                            warehouse_id=stock.warehouse_id,
                            qty=7,
                            price=new_price,
                            wholesale_price=900,
                            is_active=True,
                        )
                    ]
                )
                stock.refresh_from_db()
                self.assertEqual((stock.price, stock.old_price, stock.reserved_qty), (new_price, expected_old, 1))
                self.assertEqual(stock.qty, 7)

    def test_republication_preserves_disabled_product_and_updates_stock(self):
        self.part.image_urls = []
        self.part.save(update_fields=['image_urls', 'updated_at'])
        publish_autotrade_parts([self.part], http_client=FakeImageClient({}))
        self.part.refresh_from_db()
        product = Product.objects.get(pk=self.part.product_id)
        product.is_active = False
        product.save(update_fields=['is_active', 'updated_at'])
        ATStock.objects.filter(part=self.part).update(quantity_unpacked=7)

        publish_autotrade_parts([self.part], http_client=FakeImageClient({}))

        product.refresh_from_db()
        self.assertFalse(product.is_active)
        self.assertEqual(ProductStock.objects.get(product=product, warehouse=self.warehouse).qty, 7)

    def test_shared_publication_preserves_activity_when_resolve_missed_existing_product(self):
        from suppliers.common.publication import upsert_supplier_product

        self.part.image_urls = []
        self.part.save(update_fields=['image_urls', 'updated_at'])
        publish_autotrade_parts([self.part], http_client=FakeImageClient({}))
        self.part.refresh_from_db()
        product = Product.objects.get(pk=self.part.product_id)
        product.is_active = False
        product.save(update_fields=['is_active', 'updated_at'])
        defaults = {'name': 'Обновлённое название', 'is_active': True}

        resolved, created = upsert_supplier_product(
            product=None,
            seller=self.seller,
            catalog_brand=self.catalog_brand,
            sku=product.sku,
            product_defaults=defaults,
        )

        self.assertFalse(created)
        self.assertEqual(resolved.pk, product.pk)
        self.assertFalse(resolved.is_active)
        self.assertEqual(resolved.name, defaults['name'])
        self.assertTrue(defaults['is_active'])

    def test_publish_autotrade_part_without_pictures(self):
        self.part.image_urls = []
        self.part.save(update_fields=['image_urls', 'updated_at'])

        stats = publish_autotrade_parts([self.part], http_client=FakeImageClient({}))

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.skipped, second=0)
        self.part.refresh_from_db()
        self.assertIsNotNone(self.part.product_id)
        self.assertFalse(self.part.product.pictures.exists())

    def test_catalog_publish_etl_loads_only_part_ids(self):
        part_ids = AutoTradeCatalogPublishETL().flow_load(None)

        self.assertEqual(first=part_ids, second=[self.part.id])

    def test_publish_autotrade_parts_streams_queryset(self):
        parts = get_publishable_parts_queryset().filter(id=self.part.id)

        publish_autotrade_parts(
            parts,
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertIsNone(parts._result_cache)

    def test_publish_autotrade_part_replaces_only_autotrade_pictures(self):
        publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )
        product = Product.objects.get(id=self.part.product_id)
        foreign_picture = Picture.objects.create(product=product, source='japancar', sort_order=10)
        self.part.image_urls = ['https://img.example.com/a-1.jpg', 'https://img.example.com/a-2.jpg']
        self.part.save(update_fields=['image_urls', 'updated_at'])

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient(
                {
                    'https://img.example.com/a-1.jpg': make_image_bytes(),
                    'https://img.example.com/a-2.jpg': make_image_bytes(color='blue'),
                }
            ),
        )

        self.assertEqual(first=stats.pictures_updated, second=2)
        self.assertEqual(first=product.pictures.filter(source='autotrade').count(), second=2)
        self.assertTrue(product.pictures.filter(id=foreign_picture.id, source='japancar').exists())

    def test_publish_autotrade_part_creates_catalog_product_with_zero_stock(self):
        ATStock.objects.filter(part=self.part, warehouse=self.at_warehouse).update(
            quantity_packed=0,
            quantity_unpacked=0,
        )

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.skipped, second=0)
        self.assertEqual(first=stats.products_created, second=1)
        self.assertEqual(first=stats.stocks_updated, second=1)

        self.part.refresh_from_db()
        product = Product.objects.get(id=self.part.product_id)
        stock = ProductStock.objects.get(product=product, warehouse=self.warehouse)

        self.assertEqual(first=stock.qty, second=0)
        self.assertEqual(first=stock.wholesale_price, second=1000)
        self.assertEqual(first=stock.price, second=calc_price(1000).price)

    def test_publish_autotrade_part_syncs_mapped_enum_property(self):
        side_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Расположение (Справа/Слева)',
            data_type='enum',
            is_global=True,
        )
        any_side = AttributeChoice.objects.create(attribute=side_attribute, value='Любая')
        property_key = ATPropertyKey.objects.create(
            name='Расположение (Справа/Слева)',
            attribute=side_attribute,
        )
        ATPropertyValueMapping.objects.create(
            property_key=property_key,
            source_value=' справа=слева ',
            attribute_choice=any_side,
        )
        ATProperty.objects.create(part=self.part, key=property_key, value='Справа=Слева')

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.attributes_updated, second=3)

        product = Product.objects.get(id=self.part.product_id)
        value = ProductAttributeValue.objects.get(product=product, attribute=side_attribute)
        self.assertEqual(first=value.value_choice, second=any_side)

    def test_publish_autotrade_part_skips_unmapped_enum_property(self):
        side_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Расположение (Спереди/Сзади)',
            data_type='enum',
            is_global=True,
        )
        property_key = ATPropertyKey.objects.create(
            name='Расположение (Спереди/Сзади)',
            attribute=side_attribute,
        )
        ATProperty.objects.create(part=self.part, key=property_key, value='Спереди')

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.attributes_updated, second=2)

        product = Product.objects.get(id=self.part.product_id)
        self.assertFalse(ProductAttributeValue.objects.filter(product=product, attribute=side_attribute).exists())

    def test_publish_autotrade_part_syncs_country_mapping(self):
        self.part.country_of_origin.attribute_choice = self.japan_choice
        self.part.country_of_origin.save(update_fields=['attribute_choice', 'updated_at'])

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.attributes_updated, second=3)

        product = Product.objects.get(id=self.part.product_id)
        value = ProductAttributeValue.objects.get(product=product, attribute=self.country_attribute)
        self.assertEqual(first=value.value_choice, second=self.japan_choice)

    def test_publish_autotrade_part_syncs_numeric_property_with_conversion(self):
        height_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Высота',
            data_type='integer',
            is_global=True,
        )
        property_key = ATPropertyKey.objects.create(
            name='Высота (см)',
            attribute=height_attribute,
            conversion_function='cm_to_mm',
        )
        ATProperty.objects.create(part=self.part, key=property_key, value='12,5 см')

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.attributes_updated, second=3)

        product = Product.objects.get(id=self.part.product_id)
        value = ProductAttributeValue.objects.get(product=product, attribute=height_attribute)
        self.assertEqual(first=value.value_integer, second=125)

    def test_publish_autotrade_part_does_not_delete_existing_attribute_values(self):
        stale_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Старое значение',
            data_type='string',
            is_global=True,
        )
        existing_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='A 1',
            oem='',
            name='Existing product',
            slug='existing-product-stale-attribute',
        )
        ProductAttributeValue.objects.create(
            product=existing_product,
            attribute=stale_attribute,
            value_string='Не удалять',
        )

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertTrue(
            ProductAttributeValue.objects.filter(
                product=existing_product,
                attribute=stale_attribute,
                value_string='Не удалять',
            ).exists()
        )

    def test_publish_autotrade_parts_calls_progress_callback(self):
        progress_calls = []

        publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
            progress_callback=lambda processed, total: progress_calls.append((processed, total)),
        )

        self.assertEqual(first=progress_calls, second=[(1, 1)])

    def test_property_value_mapping_rejects_choice_from_other_attribute(self):
        side_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Расположение (Сверху/Снизу)',
            data_type='enum',
            is_global=True,
        )
        other_attribute = Attribute.objects.create(
            unit=self.catalog_unit,
            name='Расположение (Справа/Слева)',
            data_type='enum',
            is_global=True,
        )
        other_choice = AttributeChoice.objects.create(attribute=other_attribute, value='Слева')
        property_key = ATPropertyKey.objects.create(
            name='Расположение (Сверху/Снизу)',
            attribute=side_attribute,
        )
        mapping = ATPropertyValueMapping(
            property_key=property_key,
            source_value='Сверху',
            attribute_choice=other_choice,
        )

        with self.assertRaisesMessage(ValidationError, 'Вариант значения должен относиться к целевому атрибуту'):
            mapping.full_clean()

    def test_publish_autotrade_part_reuses_catalog_product_by_brand_and_normalized_vendor_code(self):
        existing_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='A 1',
            oem='5211978390',
            name='Existing product',
            slug='existing-product',
        )

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.products_created, second=0)
        self.assertEqual(first=Product.objects.count(), second=1)

        self.part.refresh_from_db()
        existing_product.refresh_from_db()
        self.assertEqual(first=self.part.product, second=existing_product)
        self.assertEqual(first=existing_product.sku, second='A-1')
        self.assertEqual(first=existing_product.sku_normalized, second='A1')
        self.assertEqual(first=existing_product.oem, second='5211978390')

    def test_publish_autotrade_part_does_not_reuse_mismatched_linked_catalog_product(self):
        wrong_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='WRONG',
            oem='',
            name='Wrong product',
            slug='wrong-product',
        )
        self.part.product = wrong_product
        self.part.save(update_fields=['product', 'updated_at'])

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.products_created, second=1)
        self.assertEqual(first=Product.objects.count(), second=2)

        self.part.refresh_from_db()
        self.assertNotEqual(first=self.part.product, second=wrong_product)
        self.assertEqual(first=self.part.product.sku, second='A-1')
        self.assertEqual(first=self.part.product.sku_normalized, second='A1')

    def test_publish_autotrade_part_reuses_catalog_product_for_sku_format_variants(self):
        existing_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='ST 290-0002',
            oem='',
            name='Existing product',
            slug='existing-product-st',
        )
        self.part.vendor_code = 'ST-290-0002'
        self.part.vendor_id = 'VIDST290'
        self.part.save(update_fields=['vendor_code', 'vendor_id', 'updated_at'])

        stats = publish_autotrade_parts(
            [self.part],
            http_client=FakeImageClient({'https://img.example.com/a-1.jpg': make_image_bytes()}),
        )

        self.assertEqual(first=stats.published, second=1)
        self.assertEqual(first=stats.products_created, second=0)
        self.assertEqual(first=Product.objects.count(), second=1)

        self.part.refresh_from_db()
        existing_product.refresh_from_db()
        self.assertEqual(first=self.part.product, second=existing_product)
        self.assertEqual(first=existing_product.sku, second='ST-290-0002')
        self.assertEqual(first=existing_product.sku_normalized, second='ST2900002')
        self.assertEqual(first=existing_product.oem, second='')

    def test_oem_cleanup_migration_clears_only_matching_vendor_id(self):
        bad_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='BAD-OEM',
            oem=self.part.vendor_id,
            name='Product with VID as OEM',
            slug='product-with-vid-as-oem',
        )
        genuine_oem_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='GENUINE-OEM',
            oem='5211978390',
            name='Product with genuine OEM',
            slug='product-with-genuine-oem',
        )
        unlinked_product = Product.objects.create(
            seller=self.seller,
            brand=self.catalog_brand,
            category=self.category,
            part_type=self.catalog_part_type,
            sku='UNLINKED-OEM',
            oem=self.part.vendor_id,
            name='Unlinked product with matching OEM',
            slug='unlinked-product-with-matching-oem',
        )
        self.part.product = bad_product
        self.part.save(update_fields=['product', 'updated_at'])
        ATPart.objects.create(
            id=101,
            brand=self.part.brand,
            part_type=self.part.part_type,
            country_of_origin=self.part.country_of_origin,
            unit=self.part.unit,
            product=genuine_oem_product,
            name='Product with genuine OEM',
            vendor_id='VID101',
            vendor_code='GENUINE-OEM',
        )

        migration = import_module('suppliers.autotrade.migrations.0014_clear_vendor_ids_from_product_oem')
        migration.clear_vendor_ids_from_product_oem(
            django_apps,
            SimpleNamespace(connection=connection),
        )

        bad_product.refresh_from_db()
        genuine_oem_product.refresh_from_db()
        unlinked_product.refresh_from_db()
        self.assertEqual(first=bad_product.oem, second='')
        self.assertEqual(first=genuine_oem_product.oem, second='5211978390')
        self.assertEqual(first=unlinked_product.oem, second=self.part.vendor_id)
