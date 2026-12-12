from contextlib import nullcontext
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from payment.base import PaymentProviderError, ProviderRefundResult
from order.services import OrderLine, place_order
from payment.models import OrderPayment, PaymentRefund
from payment.refunds import process_refund, request_refund, apply_refund_result
from payment.services import build_receipt_item
from tests.order.test_app import OrderTestBase


class RefundProcessingTests(TransactionTestCase):
    def setUp(self):
        factory = OrderTestBase()
        city = factory.create_city()
        customer = factory.create_user(1)
        seller, warehouse, store = factory.create_seller_stack(factory.create_user(2), city, 1)
        stock = factory.create_stock(factory.create_product(seller), warehouse)
        with patch('order.notifications.notify_customer_order_created'):
            order = place_order(
                customer=customer,
                city=city,
                store=store,
                delivery_method='pickup_point',
                lines=[OrderLine(stock.pk, 1)],
            )
        unit = order.fulfillment_units.get()
        self.payment = OrderPayment.objects.create(
            order=order,
            provider='yookassa',
            provider_payment_id='pay-1',
            status='paid',
            amount=1000,
            paid_amount=1000,
            paid_at=timezone.now(),
        )
        with patch('payment.tasks.process_refund_task.delay'):
            self.refund = request_refund(
                self.payment, units=[unit], amount=1000, receipt_items=[build_receipt_item(unit)]
            )

    def test_provider_is_called_outside_transaction_and_completion_is_not_repeated(self):
        with (
            patch('payment.refunds.redis_lock', return_value=nullcontext()),
            patch('payment.refunds.get_payment_provider') as provider,
        ):

            def create(payment, **kwargs):
                self.assertFalse(connection.in_atomic_block)
                self.assertEqual(payment.refund_idempotency_key, f'dvig-refund-{self.refund.pk}')
                return ProviderRefundResult('refund-1', 'succeeded', 'pay-1', 1000)

            provider.return_value.create_refund.side_effect = create
            process_refund(self.refund.pk)
            process_refund(self.refund.pk)
            provider.return_value.create_refund.assert_called_once()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1000)

    def test_unknown_response_retries_same_operation(self):
        keys = []
        with (
            patch('payment.refunds.redis_lock', return_value=nullcontext()),
            patch('payment.refunds.get_payment_provider') as provider,
        ):

            def create(payment, **kwargs):
                keys.append(payment.refund_idempotency_key)
                if len(keys) == 1:
                    raise PaymentProviderError('Ответ потерян')
                return ProviderRefundResult('refund-1', 'pending', 'pay-1', 1000)

            provider.return_value.create_refund.side_effect = create
            with self.assertRaises(PaymentProviderError):
                process_refund(self.refund.pk)
            process_refund(self.refund.pk)
        self.assertEqual(keys, [f'dvig-refund-{self.refund.pk}'] * 2)
        self.assertEqual(PaymentRefund.objects.get(pk=self.refund.pk).status, 'pending')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 0)

    def test_confirmed_cancellation_retries_with_new_provider_key(self):
        apply_refund_result(self.refund.pk, ProviderRefundResult('refund-canceled', 'canceled', 'pay-1', 1000))
        with patch('payment.tasks.process_refund_task.delay'):
            retry = request_refund(
                self.payment,
                units=list(self.payment.order.fulfillment_units.all()),
                amount=1000,
                receipt_items=self.refund.receipt_items,
            )
        with (
            patch('payment.refunds.redis_lock', return_value=nullcontext()),
            patch('payment.refunds.get_payment_provider') as provider,
        ):
            provider.return_value.create_refund.return_value = ProviderRefundResult(
                'refund-new', 'succeeded', 'pay-1', 1000
            )
            process_refund(retry.pk)
            process_refund(self.refund.pk)
            provider.return_value.create_refund.assert_called_once()
            payment = provider.return_value.create_refund.call_args.args[0]
            self.assertEqual(payment.refund_idempotency_key, f'dvig-refund-{retry.pk}')
            self.assertNotEqual(retry.pk, self.refund.pk)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1000)
