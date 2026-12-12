from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from suppliers.autotrade import etl
from suppliers.autotrade.etl import AutoTradeAvailabilityUpdateETL
from suppliers.autotrade.models import ATWarehouse


class AutoTradeAuditRegressionTests(TestCase):
    def test_availability_request_keeps_all_brands_and_rejects_article_only_fallback(self):
        ATWarehouse.objects.create(id=1, name='Основной')
        parts = [
            SimpleNamespace(id=100, vendor_code='A-1', brand=SimpleNamespace(name='BrandA'), brand_id=10),
            SimpleNamespace(id=101, vendor_code='A-1', brand=SimpleNamespace(name='BrandB'), brand_id=11),
        ]
        response = {
            'items': [
                {'article': 'A-1', 'brand': 'BrandA', 'stocks': {}},
                {'article': 'A-1', 'brand': 'BrandB', 'stocks': {}},
                {'article': 'A-1', 'stocks': {}},
                {'article': 'A-1', 'id': '100', 'stocks': {}},
            ]
        }
        with (
            patch.object(etl, 'AutoTradeClient') as client,
            patch.object(etl, 'save_autotrade_stocks', return_value={'saved': 2, 'skipped': 0}) as save,
        ):
            api = client.return_value.__enter__.return_value
            api.getStocksAndPrices.return_value = response
            stats = AutoTradeAvailabilityUpdateETL().flow_data_saturation({'batches': [parts], 'total': len(parts)})
        self.assertEqual(api.getStocksAndPrices.call_args.kwargs['items'], {'A-1': {'BrandA': 10, 'BrandB': 11}})
        self.assertEqual([item.get('id') for item in save.call_args.args[0]], [100, 101])
        self.assertEqual(stats, {'processed': 2, 'saved': 2, 'skipped': 0})
