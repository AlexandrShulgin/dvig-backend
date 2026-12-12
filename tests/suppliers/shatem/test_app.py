import json

from io import BytesIO
from decimal import Decimal
from zipfile import ZipFile
from contextlib import nullcontext
from unittest.mock import Mock, patch

from django.test import TestCase, SimpleTestCase
from django.core.exceptions import ValidationError

from httpx import Client, Request, Response, ReadTimeout, MockTransport, HTTPStatusError

from suppliers.shatem.etl import ShateMWarehouseETL, enrich_shatem_items, save_shatem_snapshot
from suppliers.shatem.client import ShateMClient
from suppliers.shatem.images import get_shatem_images
from suppliers.shatem.models import SMBrand, SMPrice, SMProduct, SMWarehouse
from suppliers.shatem.importer import CSV_COLUMNS, read_shatem_price


def price_csv(*, quantity='10>', article='001-A', price='1234.56', multiplicity='2', certificate_url=''):
    return (
        ';'.join(CSV_COLUMNS)
        + '\r\n'
        + f'KYB;{article};Амортизатор;{quantity};{multiplicity};RUB;{price};000448;0010;Нет;{certificate_url}\r\n'
    ).encode('cp1251')


class ShateMPriceTests(TestCase):
    def test_excludes_all_rows_of_duplicate_products(self):
        payload = price_csv()
        for row in [price_csv(price='999'), price_csv(quantity='5'), price_csv(article='OTHER')]:
            payload += row.split(b'\r\n', 1)[1]
        with self.assertLogs('suppliers.shatem.importer', level='WARNING') as logs:
            items = read_shatem_price(BytesIO(payload), filename='price.csv')
        self.assertEqual([item['article'] for item in items], ['OTHER'])
        self.assertEqual(len(logs.output), 2)
        for number, message in zip([3, 4], logs.output, strict=True):
            self.assertIn(f'Строка {number}', message)
            self.assertIn('повторный товар KYB 001-A', message)

    def test_invalid_certificate_row_also_counts_as_duplicate(self):
        payload = price_csv(certificate_url='invalid') + price_csv().split(b'\r\n', 1)[1]
        payload += price_csv(article='OTHER').split(b'\r\n', 1)[1]
        with self.assertLogs('suppliers.shatem.importer', level='WARNING') as logs:
            (item,) = read_shatem_price(BytesIO(payload), filename='price.csv')
        self.assertEqual(item['article'], 'OTHER')
        self.assertEqual(len(logs.output), 2)
        self.assertIn('некорректная ссылка', logs.output[0])

    def test_rejects_snapshot_containing_only_duplicate_products(self):
        payload = price_csv() + price_csv().split(b'\r\n', 1)[1]
        with self.assertLogs('suppliers.shatem.importer', level='WARNING'):
            with self.assertRaisesMessage(ValueError, 'Прайс Шате-М не содержит товаров'):
                read_shatem_price(BytesIO(payload), filename='price.csv')

    def test_skips_products_with_invalid_certificate_urls(self):
        for url in ['not-a-url', 'ftp://example.com/certificate', 'https://example.com/' + 'a' * 2048]:
            with self.subTest(url=url):
                payload = price_csv(article='INVALID', certificate_url=url)
                payload += price_csv(article='VALID', certificate_url='https://example.com/certificate').split(
                    b'\r\n', 1
                )[1]
                with self.assertLogs('suppliers.shatem.importer', level='WARNING') as logs:
                    (item,) = read_shatem_price(BytesIO(payload), filename='price.csv')
                self.assertEqual(item['article'], 'VALID')
                self.assertEqual(item['certificate_url'], 'https://example.com/certificate')
                self.assertIn('KYB INVALID', logs.output[0])
                self.assertIn('Строка 2', logs.output[0])

    def test_rejects_snapshot_when_all_certificate_urls_are_invalid(self):
        with self.assertLogs('suppliers.shatem.importer', level='WARNING'):
            with self.assertRaisesMessage(ValueError, 'Прайс Шате-М не содержит товаров'):
                read_shatem_price(BytesIO(price_csv(certificate_url='invalid')), filename='price.csv')

    def test_zero_multiplicity_defaults_to_one(self):
        for value, expected in [('0', 1), ('00', 1), ('1', 1), ('2', 2)]:
            with self.subTest(multiplicity=value):
                (item,) = read_shatem_price(BytesIO(price_csv(multiplicity=value)), filename='price.csv')
                self.assertEqual(item['minimum_order_quantity'], expected)

    def test_cp1251_zip_preserves_numbers_and_quantity_bound(self):
        source = BytesIO()
        with ZipFile(source, 'w') as archive:
            archive.writestr('nested/price.CSV', price_csv())
        source.seek(0)
        (item,) = read_shatem_price(source, filename='price.zip')
        self.assertEqual(item['description'], 'Амортизатор')
        self.assertEqual(item['barcode'], '000448')
        self.assertEqual(item['customs_code'], '0010')
        self.assertEqual(item['price'], Decimal('1234.56'))
        self.assertEqual((item['quantity'], item['quantity_type']), (10, 'more_than'))

    def test_rejects_invalid_or_ambiguous_snapshots(self):
        for payload in (
            price_csv(quantity='-1'),
            price_csv(price='NaN'),
            price_csv(quantity='1.5'),
            price_csv(quantity='32768'),
            price_csv(multiplicity='-1'),
            price_csv(multiplicity='1.5'),
            price_csv(multiplicity=''),
            price_csv(multiplicity='abc'),
            (';'.join(CSV_COLUMNS) + '\r\n').encode('cp1251'),
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                read_shatem_price(BytesIO(payload), filename='price.csv')
        source = BytesIO()
        with ZipFile(source, 'w') as archive:
            archive.writestr('one.csv', price_csv())
            archive.writestr('two.csv', price_csv())
        source.seek(0)
        with self.assertRaises(ValueError):
            read_shatem_price(source, filename='price.zip')

    def test_repeat_updates_snapshot_and_keeps_other_warehouse(self):
        warehouse = SMWarehouse.objects.create(name='Москва', code='MSK')
        other = SMWarehouse.objects.create(name='Другой', code='OTHER')
        items = read_shatem_price(BytesIO(price_csv()), filename='price.csv')
        save_shatem_snapshot(items, warehouse.pk)
        product = SMProduct.objects.get()
        product.shatem_id = 123456
        product.save()
        SMPrice.objects.create(product=product, warehouse=other, price_value=50, quantity_available=7)
        changed = read_shatem_price(BytesIO(price_csv(quantity='4', price='1500')), filename='price.csv')
        save_shatem_snapshot(changed, warehouse.pk)
        product.refresh_from_db()
        self.assertEqual(product.shatem_id, 123456)
        self.assertEqual((SMBrand.objects.count(), SMProduct.objects.count()), (1, 1))
        stock = SMPrice.objects.get(warehouse=warehouse)
        self.assertEqual(
            (stock.price_value, stock.quantity_available, stock.quantity_type), (Decimal(1500), Decimal(4), 'exact')
        )
        replacement = read_shatem_price(BytesIO(price_csv(article='NEW')), filename='price.csv')
        with patch('suppliers.shatem.etl.SMPrice.objects.bulk_create', side_effect=RuntimeError('DB failure')):
            with self.assertRaises(RuntimeError):
                save_shatem_snapshot(replacement, warehouse.pk)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity_available, 4)
        self.assertEqual(SMProduct.objects.count(), 1)
        stats = save_shatem_snapshot(replacement, warehouse.pk)
        self.assertEqual(stats['zeroed'], 1)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity_available, 0)
        self.assertEqual(SMPrice.objects.get(warehouse=other).quantity_available, 7)
        with self.assertRaises(ValueError):
            save_shatem_snapshot([], warehouse.pk)
        self.assertEqual(SMPrice.objects.get(warehouse=warehouse, product__article='NEW').quantity_available, 10)

    def test_stores_integer_prices_with_bankers_rounding(self):
        warehouse = SMWarehouse.objects.create(name='Тест округления', code='ROUNDING')
        for value, expected in [('100.5', 100), ('101.5', 102), ('101.49', 101), ('101.51', 102)]:
            with self.subTest(value=value):
                items = read_shatem_price(BytesIO(price_csv(price=value, quantity='32767')), filename='price.csv')
                save_shatem_snapshot(items, warehouse.pk)
                stock = SMPrice.objects.get(warehouse=warehouse)
                self.assertIsInstance(stock.price_value, int)
                self.assertEqual(stock.price_value, expected)
                self.assertIsInstance(stock.quantity_available, int)
                self.assertEqual(stock.quantity_available, 32767)

    def test_enriches_and_saves_ids_and_photo_urls_in_price_import(self):
        items = read_shatem_price(BytesIO(price_csv()), filename='price.csv')
        client = Mock()
        client.search_articles_batch.return_value = [
            {'article': {'id': 123456, 'code': '001-A', 'tradeMarkName': 'KYB'}},
            {'article': {'id': 999, 'code': 'OTHER', 'tradeMarkName': 'KYB'}},
        ]
        http = Client(
            transport=MockTransport(lambda request: Response(200 if request.url.path.endswith('_1.jpg') else 404))
        )
        enrich_shatem_items(items, client=client, image_client=http)
        warehouse = SMWarehouse.objects.create(name='Фото', code='PHOTO')
        stats = save_shatem_snapshot(items, warehouse.pk)
        product = SMProduct.objects.get()
        self.assertEqual(product.shatem_id, 123456)
        self.assertEqual(product.image_urls, ['https://cdn.shate-m.ru/pictures/12/123456_1.jpg'])
        self.assertEqual((stats['identified'], stats['images']), (1, 1))
        client.search_articles_batch.assert_called_once_with(keys=[{'articleCode': '001-A', 'tradeMarkName': 'KYB'}])

    def test_cdn_error_does_not_count_as_missing_photo(self):
        http = Client(transport=MockTransport(lambda request: Response(503)))
        with self.assertRaises(HTTPStatusError):
            get_shatem_images(123456, client=http)

    def test_retries_cdn_timeout_without_losing_images(self):
        attempts = []

        def handler(request):
            attempts.append(request.url.path)
            if len(attempts) == 1:
                raise ReadTimeout('Temporary CDN timeout', request=request)
            return Response(200 if request.url.path.endswith('_1.jpg') else 404)

        http = Client(transport=MockTransport(handler))
        self.assertEqual(get_shatem_images(123456, client=http), ['https://cdn.shate-m.ru/pictures/12/123456_1.jpg'])
        self.assertEqual(len(attempts), 3)


class ShateMWarehouseETLTests(TestCase):
    def setUp(self):
        self.etl = ShateMWarehouseETL()
        self.location = {'code': 'SHATE-TU01', 'name': 'Центральный склад Тюмень', 'city': 'Тюмень'}

    @patch('suppliers.shatem.etl.ShateMClient.from_constance')
    def test_loads_locations_using_configured_client(self, factory):
        client = factory.return_value.__enter__.return_value
        client.get_locations.return_value = [self.location]
        self.assertEqual(self.etl.flow_load(None), [self.location])
        client.get_locations.assert_called_once_with()

    def test_updates_existing_warehouse_and_preserves_activity(self):
        warehouse = SMWarehouse.objects.create(code='SHATE-TU01', name='Старое', city='Старый', is_active=False)
        for _ in range(2):
            self.assertEqual(self.etl.flow_save([self.location]), {'loaded': 1})
        warehouse.refresh_from_db()
        self.assertEqual((warehouse.name, warehouse.city), (self.location['name'], self.location['city']))
        self.assertFalse(warehouse.is_active)
        self.assertEqual(SMWarehouse.objects.count(), 1)

    def test_creates_warehouse_and_preserves_missing_ones(self):
        existing = SMWarehouse.objects.create(code='OTHER', name='Другой')
        self.etl.flow_save([self.location])
        created = SMWarehouse.objects.get(code='SHATE-TU01')
        self.assertEqual((created.name, created.city), (self.location['name'], self.location['city']))
        self.assertIsNone(created.warehouse_id)
        self.etl.flow_save([])
        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertEqual(SMWarehouse.objects.count(), 2)

    def test_invalid_response_does_not_save_partial_list(self):
        invalid_locations = [
            None,
            {},
            {**self.location, 'code': ''},
            {**self.location, 'city': 123},
            {**self.location, 'name': 'x' * 129},
            self.location,
        ]
        for invalid in invalid_locations:
            with self.subTest(location=invalid), self.assertRaises((ValueError, ValidationError)):
                self.etl.flow_save([self.location, invalid])
            self.assertFalse(SMWarehouse.objects.exists())


class ShateMClientTests(SimpleTestCase):
    @patch('suppliers.shatem.client.supplier_rate_limit', return_value=nullcontext())
    def test_search_articles_uses_current_query_endpoint(self, _rate_limit):
        def handler(request: Request) -> Response:
            if request.url.path == '/api/v1/auth/loginByapiKey':
                return Response(200, json={'access_token': 'token', 'expires_in': 1800})

            self.assertEqual(request.url.path, '/api/v1/articles/search')
            self.assertEqual(request.url.params['searchString'], 'OC100')
            return Response(200, json=[])

        client = ShateMClient(api_key='secret', client=Client(transport=MockTransport(handler)))

        self.assertEqual(client.search_articles('OC100'), [])

    @patch('suppliers.shatem.client.supplier_rate_limit', return_value=nullcontext())
    def test_refreshes_expired_and_rejected_tokens(self, _rate_limit):
        auth_calls = 0
        locations_calls = 0

        def handler(request: Request) -> Response:
            nonlocal auth_calls, locations_calls
            if request.url.path == '/api/v1/auth/loginByapiKey':
                auth_calls += 1
                self.assertEqual(request.content, b'apikey=secret')
                return Response(200, json={'access_token': f'token-{auth_calls}', 'expires_in': 1800})

            locations_calls += 1
            self.assertEqual(request.headers['Authorization'], f'Bearer token-{auth_calls}')
            if locations_calls == 2:
                return Response(401)
            return Response(200, json=[])

        http = Client(transport=MockTransport(handler))
        client = ShateMClient(api_key='secret', client=http)
        client._token_expires_at = 0

        self.assertEqual(client.get_locations(), [])
        self.assertEqual(client.get_locations(), [])
        self.assertEqual(auth_calls, 3)

    @patch('suppliers.shatem.client.supplier_rate_limit', return_value=nullcontext())
    def test_sends_price_filters_in_query_and_articles_in_body(self, _rate_limit):
        def handler(request: Request) -> Response:
            if request.url.path == '/api/v1/auth/loginByapiKey':
                return Response(200, json={'access_token': 'token', 'expires_in': 1800})

            self.assertEqual(request.url.params.get_list('deliveryAddressCode'), ['one', 'two'])
            self.assertEqual(request.url.params['agreementCode'], 'agreement')
            self.assertEqual(
                json.loads(request.content),
                [
                    {'articleId': 10, 'includeAnalogs': True},
                    {'articleId': 20, 'includeAnalogs': True},
                ],
            )
            return Response(200, json=[])

        client = ShateMClient(api_key='secret', client=Client(transport=MockTransport(handler)))

        self.assertEqual(
            client.search_prices(
                [10, 20],
                delivery_address_codes=['one', 'two'],
                agreement_code='agreement',
                include_analogs=True,
            ),
            [],
        )

    def test_images_stop_at_first_missing_number(self):
        def handler(request: Request) -> Response:
            number = int(request.url.path.rsplit('_', 1)[1].removesuffix('.jpg'))
            return Response(200 if number <= 2 else 404)

        http = Client(transport=MockTransport(handler))

        self.assertEqual(
            get_shatem_images(123456, client=http),
            [
                'https://cdn.shate-m.ru/pictures/12/123456_1.jpg',
                'https://cdn.shate-m.ru/pictures/12/123456_2.jpg',
            ],
        )
