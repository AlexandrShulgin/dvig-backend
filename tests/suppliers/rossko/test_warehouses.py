from unittest.mock import patch

from django.test import TestCase

from etl.models import ETLStatus
from etl.wrapper import ETLError
from suppliers.rossko.etl import RosskoWarehouseETL
from suppliers.rossko.models import RSWarehouse


class RosskoWarehouseTests(TestCase):
    def test_branch_url_must_belong_to_rossko(self):
        for url in ('http://ekb.rossko.ru', 'https://example.com', 'https://ekb.rossko.ru.example.com'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                RosskoWarehouseETL().start(authorization_domain=url)

    @patch('suppliers.rossko.etl.RosskoClient')
    def test_refresh_preserves_manual_flags_and_other_warehouses(self, client):
        existing = RSWarehouse.objects.create(code='WH1', name='Old', is_active=False)
        other = RSWarehouse.objects.create(code='OTHER', name='Other')
        client.return_value.__enter__.return_value.delivery_schema.return_value = {
            'localStocks': [{'value': 'WH1', 'name': 'Updated'}, {'value': 'WH2', 'name': 'New'}]
        }
        result = RosskoWarehouseETL(raise_errors=True).start()
        self.assertEqual(result, {'loaded': 2, 'created': 1, 'skipped': 0})
        existing.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(existing.name, 'Updated')
        self.assertFalse(existing.is_active)
        self.assertTrue(other.is_active)
        self.assertIsNone(RSWarehouse.objects.get(code='WH2').warehouse_id)

    @patch('suppliers.rossko.etl.RosskoClient')
    def test_overlong_name_is_logged_without_blocking_other_warehouses(self, client):
        name = 'Московский склад ' * 15
        existing = RSWarehouse.objects.create(code='LONG', name='Ручное название')
        client.return_value.__enter__.return_value.delivery_schema.return_value = {
            'localStocks': [{'value': 'LONG', 'name': name}, {'value': 'VALID', 'name': 'Н' * 128}]
        }
        etl = RosskoWarehouseETL(raise_errors=True, log_level='INFO', logging_extra=False)
        with self.assertLogs('RosskoWarehouseETL', level='WARNING') as logs:
            result = etl.start(authorization_domain='https://msk.rossko.ru')

        self.assertEqual(result, {'loaded': 1, 'created': 1, 'skipped': 1})
        self.assertEqual(etl.etl.status, ETLStatus.PARTIAL)
        existing.refresh_from_db()
        self.assertEqual(existing.name, 'Ручное название')
        self.assertTrue(RSWarehouse.objects.filter(code='VALID').exists())
        log = '\n'.join(logs.output)
        for value in ('https://msk.rossko.ru', 'LONG', name.strip(), '128'):
            self.assertIn(value, log)

    @patch('suppliers.rossko.etl.RosskoClient')
    def test_invalid_or_partial_payload_does_not_modify_warehouses(self, client):
        for payload in (
            {},
            {'localStocks': []},
            {'localStocks': [{'value': 'WH1', 'name': 'Valid'}, {'value': '', 'name': 'Invalid'}]},
            {'localStocks': [{'value': 'WH1', 'name': 'First'}, {'value': 'WH1', 'name': 'Duplicate'}]},
        ):
            with self.subTest(payload=payload):
                client.return_value.__enter__.return_value.delivery_schema.return_value = payload
                with self.assertRaises(ETLError):
                    RosskoWarehouseETL(raise_errors=True).start()
                self.assertFalse(RSWarehouse.objects.exists())
