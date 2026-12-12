from unittest.mock import patch

from django.test import TestCase

import pandas as pd

from suppliers.autotrade import etl
from suppliers.autotrade.etl import AutoTradeExcelPriceStockUpdateETL


class AutoTradeAuditRegressionTests(TestCase):
    def test_excel_quantity_preserves_numeric_zero_and_legacy_locations(self):
        wrapper = AutoTradeExcelPriceStockUpdateETL()
        wrapper.file_path = 'test.xlsx'
        wrapper.warehouse_id = 1
        values = [0, '0', 3, 'A1', None]
        frame = pd.DataFrame(
            [
                {'Артикул': str(index), 'ТМЦ': 'Part', 'Бренд': 'Brand', 'Цена (RUB)': 100, 'Склад': value}
                for index, value in enumerate(values)
            ]
        )
        with patch.object(etl.pd, 'read_excel', return_value=frame):
            items = wrapper.flow_load_excel(None)
        self.assertEqual([item['quantity_excel'] for item in items], [0, 0, 3, None, None])
        self.assertEqual([etl.parse_int(item['quantity_excel'], 1) for item in items], [0, 0, 3, 1, 1])
