from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from suppliers.autotrade import etl
from suppliers.autotrade.client import AutoTradeAPIError


class AutoTradeAvailabilityBatchTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.object(etl, 'config', SimpleNamespace(AUTOTRADE_API_TOKEN='test')))
        self.wrapper = etl.AutoTradeAvailabilityUpdateETL()
        self.parts = [
            SimpleNamespace(id=number, vendor_code=str(number), brand=SimpleNamespace(name='B'), brand_id=1)
            for number in range(1, 4)
        ]

    def test_saves_each_batch_before_loading_next_and_reports_committed_progress(self):
        self.wrapper.current_step = Mock()
        events = []

        def batches():
            for part in self.parts:
                events.append(('load', part.id))
                yield [part]

        def save(items, logger, **kwargs):
            events.append(('save', items[0]['id']))
            self.assertEqual(kwargs['confirmed_warehouse_ids'], [1])
            return {'saved': 1, 'skipped': 0}

        with (
            patch.object(etl.ATWarehouse, 'objects') as warehouses,
            patch.object(etl, 'AutoTradeClient') as client,
            patch.object(etl, 'save_autotrade_stocks', side_effect=save),
            patch.object(self.wrapper, '_raise_if_cancelled'),
        ):
            warehouses.filter.return_value.values_list.return_value = [1]
            client.return_value.__enter__.return_value.getStocksAndPrices.side_effect = [
                {'items': [{'id': part.id, 'stocks': {}}]} for part in self.parts
            ]
            stats = self.wrapper.flow_data_saturation({'batches': batches(), 'total': 3})
        self.assertEqual(events, [('load', 1), ('save', 1), ('load', 2), ('save', 2), ('load', 3), ('save', 3)])
        self.assertEqual(stats, {'processed': 3, 'saved': 3, 'skipped': 0})
        self.assertEqual(self.wrapper.current_step.update_processed_count.call_args.args, (3,))
        self.assertEqual(self.wrapper.current_step.update_progress.call_args.args, (100,))

    def test_api_failure_keeps_preceding_batch_committed(self):
        with (
            patch.object(etl.ATWarehouse, 'objects') as warehouses,
            patch.object(etl, 'AutoTradeClient') as client,
            patch.object(etl, 'save_autotrade_stocks', return_value={'saved': 1, 'skipped': 0}) as save,
        ):
            warehouses.filter.return_value.values_list.return_value = [1]
            client.return_value.__enter__.return_value.getStocksAndPrices.side_effect = [
                {'items': [{'id': 2, 'stocks': {}}]},
                AutoTradeAPIError('failed'),
            ]
            with self.assertRaisesMessage(AutoTradeAPIError, 'failed'):
                self.wrapper.flow_data_saturation({'batches': [[self.parts[1]], [self.parts[2]]], 'total': 2})
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0][0]['id'], 2)

    def test_catalog_is_loaded_through_iterator_without_evaluating_queryset(self):
        queryset = Mock()
        queryset.count.return_value = 3
        queryset.iterator.return_value = iter(self.parts)
        with patch.object(self.wrapper, 'get_parts_queryset', return_value=queryset):
            plan = self.wrapper.flow_load(None)
        self.assertEqual(plan['total'], 3)
        self.assertEqual(list(plan['batches']), [tuple(self.parts)])
        queryset.iterator.assert_called_once_with(chunk_size=self.wrapper.batch_size)

    def test_save_failure_does_not_advance_progress_or_load_next_batch(self):
        self.wrapper.current_step = Mock()
        with (
            patch.object(etl.ATWarehouse, 'objects') as warehouses,
            patch.object(etl, 'AutoTradeClient') as client,
            patch.object(etl, 'save_autotrade_stocks', side_effect=RuntimeError('DB failed')),
            patch.object(self.wrapper, '_raise_if_cancelled'),
        ):
            warehouses.filter.return_value.values_list.return_value = [1]
            api = client.return_value.__enter__.return_value
            api.getStocksAndPrices.return_value = {'items': [{'id': 2, 'stocks': {}}]}
            with self.assertRaisesMessage(RuntimeError, 'DB failed'):
                self.wrapper.flow_data_saturation({'batches': [[self.parts[1]], [self.parts[2]]], 'total': 2})
        api.getStocksAndPrices.assert_called_once()
        self.wrapper.current_step.update_progress.assert_not_called()

    def test_unconfirmed_product_is_not_passed_to_stock_writer(self):
        with (
            patch.object(etl.ATWarehouse, 'objects') as warehouses,
            patch.object(etl, 'AutoTradeClient') as client,
            patch.object(etl, 'save_autotrade_stocks', return_value={'saved': 0, 'skipped': 0}) as save,
        ):
            warehouses.filter.return_value.values_list.return_value = [1]
            client.return_value.__enter__.return_value.getStocksAndPrices.return_value = {'items': []}
            self.wrapper.flow_data_saturation({'batches': [[self.parts[1]]], 'total': 1})
        self.assertEqual(save.call_args.args[0], [])
        self.assertTrue(self.wrapper._partial_step)
