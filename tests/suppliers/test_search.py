from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import patch, MagicMock

from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model

from httpx import Request, Response

from suppliers.search import (
    group_offers,
    search_shatem,
    _result_sections,
    search_autotrade,
    search_suppliers,
    SupplierNotConfiguredError,
)
from suppliers.rossko.client import RosskoAPIClient


class SupplierSearchTests(SimpleTestCase):
    def test_combines_partial_results(self):
        def found(_query):
            return [
                {
                    'supplier': 'A',
                    'brand': 'Brand',
                    'article': 'B-2',
                    'name': 'Аналог',
                    'warehouse': 'Склад 1',
                    'delivery': '1 дн.',
                    'delivery_rank': 1,
                    'exact': False,
                    'stock': 1,
                    'price': Decimal(100),
                },
            ]

        def disabled(_query):
            raise SupplierNotConfiguredError('Нет ключа')

        def failed(_query):
            raise RuntimeError('API недоступен')

        with (
            patch('suppliers.search.SUPPLIER_SEARCHERS', (('A', found), ('B', disabled), ('C', failed))),
            patch('suppliers.search.cache.get', return_value=None),
            patch('suppliers.search._attach_catalog_urls'),
        ):
            result = search_suppliers('A-1')

        self.assertFalse(result['sections'][0]['exact'])
        self.assertEqual([status['state'] for status in result['statuses']], ['ok', 'disabled', 'error'])

    def test_groups_warehouse_offers_by_supplier_brand_and_article(self):
        offers = [
            {
                'supplier': 'ShateM',
                'brand': 'BOSCH',
                'article': 'A-1',
                'name': 'Насос',
                'warehouse': 'Центральный',
                'delivery': '2026-10-02',
                'exact': True,
                'stock': 2,
                'price': Decimal(120),
            },
            {
                'supplier': 'ShateM',
                'brand': 'BOSCH',
                'article': 'A1',
                'name': 'Насос',
                'warehouse': 'Западный',
                'delivery': '2026-10-03',
                'exact': True,
                'stock': 1,
                'price': Decimal(100),
            },
        ]

        groups = group_offers(offers)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['warehouse_count'], 2)
        self.assertEqual(groups[0]['min_price'], Decimal(100))
        self.assertEqual(groups[0]['offers'][0]['warehouse'], 'Западный')

    def test_sorts_products_by_delivery_or_price(self):
        offers = [
            {
                'supplier': 'ForumAuto',
                'brand': 'A',
                'article': article,
                'name': article,
                'warehouse': article,
                'delivery': f'{delivery_rank} ч.',
                'delivery_rank': delivery_rank,
                'exact': False,
                'stock': 1,
                'price': price,
            }
            for article, delivery_rank, price in (
                ('SLOW', 20, Decimal(10)),
                ('FAST', 2, Decimal(20)),
            )
        ]

        self.assertEqual(group_offers(offers, sort_by='delivery')[0]['article'], 'FAST')
        self.assertEqual(group_offers(offers, sort_by='price')[0]['article'], 'SLOW')

    def test_shatem_uses_actual_stock_location(self):
        client = MagicMock()
        client.get_locations.return_value = [
            {'code': 'EKB', 'name': 'Екатеринбург'},
            {'code': 'MSK', 'name': 'Москва'},
        ]
        client.search_articles.return_value = [{'article': {'id': 1}}]
        client.search_prices_with_article_info.return_value = [
            {
                'article': {'tradeMarkName': 'BOSCH', 'code': 'A1', 'name': 'Насос'},
                'prices': [
                    {
                        'locationCode': 'EKB',
                        'locationCodeReal': 'MSK',
                        'quantity': {'available': 1},
                        'price': {'value': 100},
                        'deliveryDateTimes': [{'deliveryDateTime': '2026-10-02T08:00:00'}],
                    }
                ],
            }
        ]
        context = MagicMock()
        context.__enter__.return_value = client

        with (
            patch('suppliers.search.config', SimpleNamespace(SHATEM_API_KEY='key')),
            patch('suppliers.search.ShateMClient.from_constance', return_value=context),
        ):
            offers = search_shatem('A1')

        self.assertEqual(offers[0]['warehouse'], 'Москва · MSK')

    def test_autotrade_preserves_relation_to_oem_query(self):
        client = MagicMock()
        client.getItemsByQuery.return_value = {
            'items': [
                {
                    'brand': 'SAT',
                    'article': 'ST-FP06',
                    'name': 'Топливный насос',
                    'type': 'component',
                    'stocks': {'1': {'quantity_packed': 1, 'price': 100}},
                }
            ]
        }
        context = MagicMock()
        context.__enter__.return_value = client
        warehouses = MagicMock()
        warehouses.values.return_value = [{'id': 1, 'name': 'Екатеринбург', 'legend': 'EKB'}]

        with (
            patch('suppliers.search.config', SimpleNamespace(AUTOTRADE_API_TOKEN='key')),
            patch('suppliers.search.ATWarehouse.objects.filter', return_value=warehouses),
            patch('suppliers.search.AutoTradeClient', return_value=context),
        ):
            offers = search_autotrade('17040-SAA-000')

        self.assertEqual(offers[0]['query'], '17040-SAA-000')
        self.assertEqual(offers[0]['relation'], 'Сопутствующий товар')


@override_settings(
    SESSION_ENGINE='django.contrib.sessions.backends.db',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class SupplierSearchViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(
            username='supplier-search',
            email='supplier-search@example.com',
            password='password',
            first_name='Supplier',
            last_name='Search',
            phone='+79990009999',
        )

    def test_renders_api_results(self):
        self.client.force_login(self.user)
        groups = group_offers(
            [
                {
                    'supplier': 'ForumAuto',
                    'brand': 'NGK',
                    'article': 'A-1',
                    'name': 'Свеча',
                    'stock': 3,
                    'price': Decimal('123.45'),
                    'delivery': '1 дн.',
                    'delivery_rank': 1,
                    'warehouse': 'Склад ЕКБ',
                    'exact': True,
                    'query': 'A-1',
                    'relation': 'Точное совпадение',
                    'supplier_url': 'https://itrade.forum-auto.ru/shop/',
                    'catalog_url': 'https://example.com/catalog/a-1',
                },
                {
                    'supplier': 'ForumAuto',
                    'brand': 'Denso',
                    'article': 'B-2',
                    'name': 'Свеча-аналог',
                    'stock': 2,
                    'price': Decimal(100),
                    'delivery': '2 дн.',
                    'delivery_rank': 2,
                    'warehouse': 'Склад Москва',
                    'exact': False,
                    'query': 'A-1',
                    'relation': 'Результат по запросу',
                },
            ],
            sort_by='delivery',
        )
        result = {
            'sections': _result_sections(groups),
            'product_count': 2,
            'offer_count': 2,
            'statuses': [{'name': 'ForumAuto', 'state': 'ok', 'count': 2}],
        }

        with patch('suppliers.views.search_suppliers', return_value=result) as search:
            response = self.client.get(
                reverse('supplier_search'),
                {'query': 'A-1', 'sort': 'delivery'},
                secure=True,
            )

        self.assertContains(response, 'ForumAuto')
        self.assertContains(response, 'Склад ЕКБ')
        self.assertContains(response, '123,45')
        self.assertContains(response, 'Точное совпадение')
        self.assertContains(response, 'Результат по запросу')
        self.assertContains(response, 'У поставщика')
        self.assertContains(response, 'В каталоге DVIG')
        content = response.content.decode()
        self.assertLess(content.index('Склад ЕКБ'), content.index('Склад Москва'))
        search.assert_called_once_with('A-1', sort_by='delivery')


class RosskoSearchClientTests(SimpleTestCase):
    def test_posts_soap_request_instead_of_loading_wsdl(self):
        xml = """
            <Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/">
              <Body><GetSearchResponse><SearchResult><Success>true</Success></SearchResult></GetSearchResponse></Body>
            </Envelope>
        """
        response = Response(
            200,
            text=xml,
            request=Request('POST', 'https://api.rossko.ru/service/v2.1/GetSearch'),
        )
        client = RosskoAPIClient(key1='one', key2='two')
        client._client = MagicMock()
        client._client.get.return_value = response
        client._client.post.return_value = response

        result = RosskoAPIClient._request.__wrapped__(client, 'GetSearch', text='333114', delivery_id='000000001')

        self.assertEqual(result['Body']['GetSearchResponse']['SearchResult']['Success'], 'true')
        client._client.post.assert_called_once()
        client._client.get.assert_not_called()

    def test_uses_documented_parameters_and_strips_xml_namespaces(self):
        xml = """
            <Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/">
              <Body><GetSearchResponse><SearchResult><Success>true</Success></SearchResult></GetSearchResponse></Body>
            </Envelope>
        """
        self.assertEqual(
            RosskoAPIClient._parse_xml(xml),
            {'Body': {'GetSearchResponse': {'SearchResult': {'Success': 'true'}}}},
        )

        client = RosskoAPIClient(key1='one', key2='two')
        try:
            with patch.object(client, '_request', return_value={}) as request:
                client.get_search(part='333114', brand='KYB')
            request.assert_called_once_with('GetSearch', text='KYB 333114', delivery_id='000000001')
        finally:
            client.close()
