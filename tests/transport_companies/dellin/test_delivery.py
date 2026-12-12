from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.core.cache import cache

from httpx import HTTPError

from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
from tests.order.test_app import OrderTestBase
from transport_companies.dellin.tasks import inspect_dellin_delivery_statuses_task
from transport_companies.dellin.services import DELLIN_ORDER_STATUSES_URL, get_dellin_order_statuses


class DellinStatusesApiTests(SimpleTestCase):
    def test_uses_official_api_and_configured_key(self):
        data = {'metadata': {'status': 200}, 'statuses': []}
        with (
            patch('transport_companies.dellin.services.config', Mock(DELLIN_APPKEY='test-key')),
            patch('transport_companies.dellin.services.post', return_value=Mock(json=lambda: data)) as post,
        ):
            self.assertEqual(get_dellin_order_statuses('123'), data)
        post.assert_called_once_with(
            DELLIN_ORDER_STATUSES_URL,
            json={'appkey': 'test-key', 'orderID': '123', 'category': ['EXECUTIONS']},
            timeout=30,
        )

    def test_api_errors_and_malformed_statuses_are_rejected(self):
        for data in (
            {'metadata': {'status': 500}, 'statuses': []},
            {'metadata': {'status': 200}},
            {'metadata': {'status': 200}, 'statuses': None},
            {'metadata': {'status': 200}, 'statuses': [None]},
        ):
            with (
                self.subTest(data=data),
                patch('transport_companies.dellin.services.config', Mock(DELLIN_APPKEY='test-key')),
                patch('transport_companies.dellin.services.post', return_value=Mock(json=lambda data=data: data)),
                self.assertRaises(ValueError),
            ):
                get_dellin_order_statuses('123')


class DellinDeliveryInspectionTests(OrderTestBase):
    def setUp(self):
        cache.delete('dellin:inspection-cursor')
        self.addCleanup(cache.delete, 'dellin:inspection-cursor')
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.seller, _, _ = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.orders = [
            Order.objects.create(
                customer=self.customer,
                seller=self.seller,
                city=self.city,
                delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
                transport_company_code='dellin',
                status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
                tracking_number=str(index),
            )
            for index in (1, 2, 3)
        ]
        self.orders.sort(key=lambda order: order.pk)

    @patch('transport_companies.dellin.tasks.get_dellin_order_statuses', return_value={'statuses': []})
    def test_pages_advance_and_wrap_instead_of_rechecking_only_first_orders(self, get_statuses):
        for _ in range(4):
            inspect_dellin_delivery_statuses_task.run(limit=1)
        self.assertEqual(
            [call.args[0] for call in get_statuses.call_args_list],
            [order.tracking_number for order in [*self.orders, self.orders[0]]],
        )

    @patch('order.services.complete_carrier_delivery')
    @patch('transport_companies.dellin.tasks.get_dellin_order_statuses')
    def test_transit_arrival_payment_and_missing_completion_time_do_not_complete_order(self, get_statuses, complete):
        statuses = [
            {'code': 'INWAY', 'category': 'EXECUTIONS', 'setTime': '2026-09-07T12:49:51'},
            {'code': 'ARRIVED', 'category': 'EXECUTIONS', 'setTime': '2026-09-07T12:49:51'},
            {'code': 'COMPLETED', 'category': 'PAYMENTS', 'setTime': '2026-09-07T12:49:51'},
            {'code': 'COMPLETED', 'category': 'EXECUTIONS'},
            {'code': 'COMPLETED', 'category': 'EXECUTIONS', 'setTime': 'invalid'},
        ]
        for status in statuses:
            with self.subTest(status=status):
                get_statuses.return_value = {'statuses': [status]}
                inspect_dellin_delivery_statuses_task.run()
        complete.assert_not_called()

    @patch('order.services.complete_carrier_delivery')
    @patch('transport_companies.dellin.tasks.get_dellin_order_statuses')
    def test_one_failed_request_does_not_stop_other_orders(self, get_statuses, complete):
        get_statuses.side_effect = [
            HTTPError('Unavailable'),
            {'statuses': [{'code': 'COMPLETED', 'category': 'EXECUTIONS', 'setTime': '2026-09-07T12:49:51+03:00'}]},
            {'statuses': []},
        ]
        result = inspect_dellin_delivery_statuses_task.run()
        self.assertIn('error', result[0])
        self.assertEqual(len(result), 3)
        complete.assert_called_once()
        self.assertEqual(complete.call_args.args[0].pk, self.orders[1].pk)
        self.assertEqual(complete.call_args.kwargs['completed_at'].isoformat(), '2026-09-07T12:49:51+03:00')

    @patch('transport_companies.dellin.tasks.get_dellin_order_statuses', return_value={'statuses': []})
    def test_only_dellin_orders_in_delivery_with_tracking_are_queried(self, get_statuses):
        for order, updates in zip(
            self.orders,
            (
                {'transport_company_code': 'cdek'},
                {'status': OrderStatusChoices.COMPLETED},
                {'tracking_number': ''},
            ),
            strict=True,
        ):
            Order.objects.filter(pk=order.pk).update(**updates)
        self.assertEqual(inspect_dellin_delivery_statuses_task.run(), [])
        get_statuses.assert_not_called()
