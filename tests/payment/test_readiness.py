from datetime import timedelta
from contextlib import nullcontext
from unittest.mock import patch

from django.utils import timezone
from django.core.exceptions import ValidationError

from payment.base import ProviderPaymentState, ProviderRefundResult, ProviderPaymentResult
from order.services import OrderLine, place_order, cancel_order
from payment.models import OrderPayment, PaymentRefund
from payment.refunds import request_refund, apply_refund_result
from payment.services import _prepare_payment_for_order, apply_provider_payment_state
from tests.order.test_app import OrderTestBase


class PaymentReadinessTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        seller, warehouse, store = self.create_seller_stack(self.create_user(2), self.city, 1)
        stock = self.create_stock(self.create_product(seller), warehouse, qty=2)
        self.order = place_order(
            customer=self.customer,
            city=self.city,
            store=store,
            delivery_method='pickup_point',
            lines=[OrderLine(stock.pk, 2)],
        )
        self.units = list(self.order.fulfillment_units.order_by('id'))
        self.payment = OrderPayment.objects.create(
            order=self.order,
            provider='yookassa',
            amount=2000,
            paid_amount=2000,
            paid_at=timezone.now(),
            status='paid',
            provider_payment_id='payment-1',
        )

    def request(self, units=None, amount=1000, key=None):
        return request_refund(
            self.payment,
            units=units or [self.units[0]],
            amount=amount,
            receipt_items=[
                {'description': 'Товар', 'quantity': '1', 'amount': {'value': str(amount), 'currency': 'RUB'}}
            ],
            request_key=key,
        )

    def test_pending_refund_does_not_claim_money_returned(self):
        refund = self.request()
        apply_refund_result(refund.pk, ProviderRefundResult('refund-1', 'pending'))
        self.payment.refresh_from_db()
        self.units[0].refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 0)
        self.assertIsNone(self.units[0].customer_refunded_at)

    def test_refund_confirmation_is_idempotent(self):
        refund = self.request()
        result = ProviderRefundResult('refund-1', 'succeeded')
        apply_refund_result(refund.pk, result)
        apply_refund_result(refund.pk, result)
        self.payment.refresh_from_db()
        self.units[0].refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1000)
        self.assertEqual(self.units[0].customer_refunded_amount, 1000)

    def test_pending_request_reserves_money_and_units(self):
        first = self.request()
        self.assertEqual(self.request().pk, first.pk)
        with self.assertRaises(ValidationError):
            self.request(units=self.units, amount=2000, key='other')

    def test_canceled_provider_refund_does_not_change_payment(self):
        refund = self.request()
        apply_refund_result(refund.pk, ProviderRefundResult('refund-1', 'canceled'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 0)

    def test_confirmed_cancellation_creates_new_idempotent_refund_attempt(self):
        first = self.request()
        apply_refund_result(first.pk, ProviderRefundResult('refund-canceled', 'canceled'))
        with patch('payment.tasks.process_refund_task.delay') as enqueue, self.captureOnCommitCallbacks(execute=True):
            retry = self.request()
            duplicate = self.request()
        self.assertNotEqual(first.pk, retry.pk)
        self.assertNotEqual(first.request_key, retry.request_key)
        self.assertEqual(duplicate.pk, retry.pk)
        self.assertEqual(retry.status, 'pending')
        enqueue.assert_called_once_with(retry.pk)
        first.refresh_from_db()
        self.assertEqual(first.status, 'canceled')
        self.assertEqual(first.provider_refund_id, 'refund-canceled')

    def test_review_refund_is_not_replaced(self):
        first = self.request()
        PaymentRefund.objects.filter(pk=first.pk).update(status='review')
        self.assertEqual(self.request().pk, first.pk)
        self.assertEqual(PaymentRefund.objects.count(), 1)

    def test_canceled_refund_retry_rechecks_available_balance(self):
        first = self.request()
        apply_refund_result(first.pk, ProviderRefundResult('refund-canceled', 'canceled'))
        self.request(units=[self.units[1]], amount=1500, key='other-units')
        with self.assertRaises(ValidationError):
            self.request()
        self.assertEqual(PaymentRefund.objects.count(), 2)

    def test_canceled_order_refund_is_retried_by_reconciliation(self):
        from payment.tasks import reconcile_payments_task

        cancel_order(self.order)
        first = PaymentRefund.objects.get(payment=self.payment)
        apply_refund_result(first.pk, ProviderRefundResult('refund-canceled', 'canceled'))
        reconcile_payments_task()
        retry = PaymentRefund.objects.get(payment=self.payment, status='pending')
        self.assertNotEqual(first.pk, retry.pk)
        self.assertEqual(retry.amount, 2000)

    def test_cancellation_queues_refund_without_external_call(self):
        with patch('payment.providers.YooKassaProvider.create_refund') as provider:
            cancel_order(self.order)
        provider.assert_not_called()
        self.assertEqual(PaymentRefund.objects.get().amount, 2000)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 0)

    def test_late_payment_does_not_buy_stock_for_canceled_order(self):
        self.payment.paid_amount = 0
        self.payment.paid_at = None
        self.payment.status = 'pending'
        self.payment.save()
        cancel_order(self.order)
        with patch('suppliers.services.create_supplier_orders_for_order') as suppliers:
            apply_provider_payment_state(ProviderPaymentState('payment-1', 'succeeded', True, 2000))
        suppliers.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'canceled')
        self.assertEqual(PaymentRefund.objects.get().amount, 2000)

    def test_payment_is_blocked_until_delivery_price_is_confirmed(self):
        self.order.delivery_quote_confirmed = False
        self.order.save()
        with self.assertRaises(ValidationError):
            _prepare_payment_for_order(order=self.order, provider='yookassa')

    def test_partial_payment_cancellation_preserves_refund_for_review(self):
        self.payment.paid_amount = 500
        self.payment.save()
        cancel_order(self.order)
        self.order.refresh_from_db()
        refund = PaymentRefund.objects.get(payment=self.payment)
        self.assertEqual(self.order.status, 'canceled')
        self.assertEqual((refund.amount, refund.status), (500, 'review'))

    def test_webhook_before_creation_response_binds_provider_id(self):
        self.payment.status = 'pending'
        self.payment.paid_amount = 0
        self.payment.paid_at = None
        self.payment.provider_payment_id = ''
        self.payment.save()
        apply_provider_payment_state(
            ProviderPaymentState(
                'new-external-id',
                'succeeded',
                True,
                2000,
                metadata={'order_payment_id': str(self.payment.pk)},
            )
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.provider_payment_id, 'new-external-id')
        self.assertEqual(self.payment.paid_amount, 2000)

    def test_old_unknown_payment_is_not_reissued_outside_provider_window(self):
        self.payment.paid_amount = 0
        self.payment.status = 'pending'
        self.payment.provider_payment_id = ''
        self.payment.creation_started_at = timezone.now() - timedelta(hours=24)
        self.payment.save()
        OrderPayment.objects.filter(pk=self.payment.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        with self.assertRaises(ValidationError):
            _prepare_payment_for_order(order=self.order, provider='yookassa')

    def test_reconciliation_does_not_reissue_unknown_saved_card_charge(self):
        from payment.tasks import reconcile_payments_task

        self.payment.status = 'pending'
        self.payment.provider_payment_id = ''
        self.payment.paid_amount = 0
        self.payment.creation_payload = {}
        self.payment.creation_started_at = None
        self.payment.save()
        OrderPayment.objects.filter(pk=self.payment.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        with patch('payment.tasks.get_payment_provider') as provider:
            reconcile_payments_task()
        provider.assert_not_called()

    def test_legacy_unknown_rows_do_not_starve_recoverable_payment(self):
        from payment.tasks import reconcile_payments_task

        old = timezone.now() - timedelta(hours=24)
        OrderPayment.objects.bulk_create(
            [
                OrderPayment(
                    order=self.order, provider='yookassa', amount=2000, status='pending', creation_started_at=old
                )
                for _ in range(101)
            ]
        )
        OrderPayment.objects.filter(creation_started_at=old).update(updated_at=old)
        self.payment.status = 'pending'
        self.payment.paid_amount = 0
        self.payment.provider_payment_id = ''
        self.payment.creation_payload = {'amount': {'value': '2000.00', 'currency': 'RUB'}}
        self.payment.creation_started_at = timezone.now() - timedelta(minutes=5)
        self.payment.save()
        OrderPayment.objects.filter(pk=self.payment.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        with (
            patch('payment.tasks.get_payment_provider') as provider,
            patch('payment.tasks.logger'),
            patch('payment.services._apply_payment_creation_result'),
        ):
            reconcile_payments_task()
        provider.return_value.create_payment.assert_called_once()
        self.assertEqual(provider.return_value.create_payment.call_args.args[0].pk, self.payment.pk)

    def test_unknown_pending_charge_cannot_be_replaced_by_checkout_retry(self):
        self.payment.status = 'pending'
        self.payment.paid_amount = 0
        self.payment.provider_payment_id = ''
        self.payment.creation_payload = {}
        self.payment.save()
        OrderPayment.objects.filter(pk=self.payment.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        with self.assertRaises(ValidationError):
            _prepare_payment_for_order(order=self.order, provider='yookassa')

    def test_recovered_creation_is_reconciled_without_webhook(self):
        from payment.tasks import reconcile_payments_task

        self.payment.status = 'created'
        self.payment.paid_amount = 0
        self.payment.paid_at = None
        self.payment.provider_payment_id = ''
        self.payment.creation_payload = {'amount': {'value': '2000.00', 'currency': 'RUB'}}
        self.payment.creation_started_at = timezone.now() - timedelta(minutes=5)
        self.payment.save()
        OrderPayment.objects.filter(pk=self.payment.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        with (
            patch('common.locks.redis_lock', return_value=nullcontext()),
            patch('payment.tasks.get_payment_provider') as provider,
        ):
            provider.return_value.create_payment.return_value = ProviderPaymentResult('recovered-payment', None)
            provider.return_value.fetch_payment.return_value = ProviderPaymentState(
                'recovered-payment', 'succeeded', True, 2000
            )
            reconcile_payments_task()
        provider.return_value.fetch_payment.assert_called_once_with('recovered-payment')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')
        self.assertEqual(self.payment.paid_amount, 2000)

    def test_return_request_does_not_overwrite_fast_refund_confirmation(self):
        from payment.services import refund_units
        from fulfillment.services import refund_customer_return_unit

        unit = self.units[0]
        unit.status = 'return_pending'
        unit.save(update_fields=['status'])
        superuser = self.create_user(3)
        superuser.is_superuser = True

        def confirm_refund(payment, units, **kwargs):
            refund_units(payment, units, **kwargs)
            refund = PaymentRefund.objects.get(payment=payment)
            apply_refund_result(refund.pk, ProviderRefundResult('fast-refund', 'succeeded'))

        with patch('payment.services.refund_units', side_effect=confirm_refund):
            refund_customer_return_unit(unit=unit, user=superuser)
        unit.refresh_from_db()
        self.assertEqual(unit.customer_refunded_amount, unit.retail_amount)
        self.assertIsNotNone(unit.customer_refunded_at)
        self.assertEqual(unit.customer_refunded_by, superuser)
