import uuid

from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django.core.exceptions import ValidationError, PermissionDenied

from payment.base import ProviderRefundResult
from finance.models import CashFlow, FinanceAccount, FinanceOperation, FinanceOperationTypeChoices
from order.services import hard_delete_orders
from payment.models import OrderPayment, PaymentRefund
from payment.refunds import apply_refund_result
from payment.services import refund_yookassa_payments_for_canceled_order
from fulfillment.models import (
    FulfillmentEvent,
    FulfillmentUnitStatusChoices as S,
)
from fulfillment.returns import allocate_refund, process_customer_return
from fulfillment.services import set_unit_status, ensure_units_for_order
from tests.fulfillment.test_app import FulfillmentTestMixin


class CustomerReturnTests(FulfillmentTestMixin, TestCase):
    def setUp(self):
        self.owner = self.create_user(1, staff=True)
        self.admin = self.create_user(2, staff=True, superuser=True)
        self.customer = self.create_user(3)
        city = self.create_city()
        seller, warehouse = self.create_seller_stack(self.owner, city, 1)
        self.pickup = self.create_pickup_point(self.owner, city)
        self.create_manager_membership(manager=self.owner, pickup_point=self.pickup)
        self.order, self.item = self.create_order_item(
            customer=self.customer,
            pickup_point=self.pickup,
            seller=seller,
            warehouse=warehouse,
            quantity=2,
        )
        ensure_units_for_order(self.order)
        self.order.fulfillment_units.update(status=S.ISSUED)
        self.units = list(self.order.fulfillment_units.select_related('order_item').order_by('pk'))
        self.payment = OrderPayment.objects.create(
            order=self.order,
            provider='external_platform',
            status='paid',
            amount=2000,
            paid_amount=2000,
            paid_at=timezone.now() - timedelta(days=5),
        )
        self.account = FinanceAccount.objects.create(name='Банк', type='bank', seller=seller)
        self.url = reverse('admin:order_order_customer_return', args=(self.order.pk,))
        self.key = str(uuid.uuid4())

    def run_return(self, **overrides):
        data = {
            'order': self.order,
            'unit_ids': [unit.pk for unit in self.units],
            'user': self.admin,
            'state': 'waived',
            'reason_type': 'warranty',
            'comment': 'Дефект. Возврат доставки не нужен',
            'money_action': 'external',
            'payment': self.payment,
            'amount': 1501,
            'occurred_at': timezone.now() - timedelta(days=1),
            'reference': 'ДРОМ: возврат 123',
            'account': self.account,
            'request_key': self.key,
        }
        data.update(overrides)
        return process_customer_return(**data)

    def post_data(self, **overrides):
        data = {
            'units': [unit.pk for unit in self.units],
            'state': 'waived',
            'reason_type': 'warranty',
            'comment': 'Брак, оставляем клиенту',
            'money_action': 'external',
            'payment': self.payment.pk,
            'amount': '1501',
            'occurred_at': timezone.localtime(timezone.now() - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M'),
            'reference': 'ДРОМ 123',
            'account': self.account.pk,
            'request_key': self.key,
        }
        data.update(overrides)
        return data

    def test_external_partial_waiver_records_payment_units_and_cash_flow(self):
        with patch('payment.refunds.get_payment_provider') as provider:
            refund = self.run_return()
        provider.assert_not_called()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1501)
        self.assertEqual(self.payment.status, 'partially_refunded')
        self.assertEqual(refund.status, 'succeeded')
        self.assertEqual(refund.recorded_by, self.admin)
        self.assertEqual(refund.external_reference, 'ДРОМ: возврат 123')
        units = list(self.order.fulfillment_units.order_by('pk'))
        self.assertEqual([unit.customer_refunded_amount for unit in units], [751, 750])
        self.assertTrue(all(unit.status == S.RETURN_WAIVED for unit in units))
        self.assertTrue(all(unit.return_received_at is None for unit in units))
        self.assertTrue(all(unit.customer_refunded_by == self.admin for unit in units))
        self.assertTrue(all(unit.updated_at > refund.occurred_at for unit in units))
        self.assertFalse(self.order.fulfillment_units.filter(status=S.RETURN_PENDING).exists())
        operation = refund.finance_operation
        self.assertEqual(operation.type, FinanceOperationTypeChoices.ORDER_REFUND)
        self.assertEqual(operation.occurred_at, refund.occurred_at)
        flow = operation.cash_flows.get()
        self.assertEqual((flow.amount, flow.direction, flow.account_from), (1501, 'outcome', self.account))

    def test_second_partial_refund_can_complete_remaining_cost(self):
        self.run_return()
        self.run_return(state='keep', amount=499, reference='ДРОМ: возврат 124', request_key=str(uuid.uuid4()))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')
        self.assertEqual(self.payment.refunded_amount, 2000)
        self.assertEqual(
            list(self.order.fulfillment_units.values_list('customer_refunded_amount', flat=True)), [1000, 1000]
        )
        self.assertEqual(CashFlow.objects.filter(direction='outcome').count(), 2)

    def test_duplicate_submission_does_not_duplicate_money_or_events(self):
        first = self.run_return()
        event_count = FulfillmentEvent.objects.count()
        second = self.run_return()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(FulfillmentEvent.objects.count(), event_count)
        self.assertEqual(PaymentRefund.objects.count(), 1)
        self.assertEqual(FinanceOperation.objects.count(), 1)

    def test_reused_key_with_changed_amount_is_rejected(self):
        self.run_return()
        with self.assertRaises(ValidationError):
            self.run_return(amount=100)

    def test_same_external_reference_cannot_be_recorded_with_new_key(self):
        self.run_return(amount=500)
        with self.assertRaises(ValidationError):
            self.run_return(amount=500, request_key=str(uuid.uuid4()))
        self.assertEqual(PaymentRefund.objects.count(), 1)

    def test_money_can_be_recorded_while_goods_are_in_return_transit(self):
        refund = self.run_return(state='shipped', tracking_number='СДЭК 123', shipped_at=timezone.now())
        unit = self.order.fulfillment_units.first()
        self.assertEqual(unit.status, S.RETURN_IN_TRANSIT)
        self.assertEqual(unit.return_tracking_number, 'СДЭК 123')
        self.assertIsNone(unit.return_received_at)
        self.assertEqual(refund.status, 'succeeded')

    def test_shipped_return_keeps_warranty_reason_after_acceptance(self):
        self.run_return(state='shipped', tracking_number='123', shipped_at=timezone.now(), money_action='none')
        unit = self.order.fulfillment_units.first()
        set_unit_status(unit=unit, status=S.RETURN_PENDING, user=self.owner, comment='Получили возврат')
        unit.refresh_from_db()
        self.assertEqual(unit.return_reason_type, 'warranty')
        self.assertEqual(unit.return_received_by, self.owner)
        self.assertIsNotNone(unit.return_received_at)

    def test_waived_return_is_absent_from_receiving_queue(self):
        self.run_return()
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:fulfillment_fulfillmentunit_customer_returns'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Нет возвратов от клиентов для приемки.')

    def test_acceptance_queue_includes_return_in_transit(self):
        self.run_return(state='shipped', tracking_number='123', shipped_at=timezone.now(), money_action='none')
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:fulfillment_fulfillmentunit_customer_returns'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Нет возвратов от клиентов для приемки.')

    def test_invalid_data_rolls_back_goods_and_money(self):
        cases = [
            {'amount': 2001},
            {'amount': 0},
            {'reference': ''},
            {'account': None},
            {'occurred_at': timezone.now() + timedelta(days=1)},
            {'occurred_at': self.payment.paid_at - timedelta(days=1)},
            {'state': 'shipped', 'tracking_number': '', 'shipped_at': timezone.now()},
            {'state': 'shipped', 'tracking_number': '123', 'shipped_at': timezone.now() + timedelta(days=1)},
            {'reason_type': 'invalid'},
            {'comment': ''},
            {'unit_ids': []},
            {'money_action': 'yookassa'},
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValidationError):
                self.run_return(**case)
            self.assertFalse(PaymentRefund.objects.exists())
            self.assertFalse(FinanceOperation.objects.exists())
            self.assertEqual(set(self.order.fulfillment_units.values_list('status', flat=True)), {S.ISSUED})

    def test_inactive_or_foreign_or_technical_account_is_rejected(self):
        for values in ({'is_active': False}, {'type': 'expense'}):
            FinanceAccount.objects.filter(pk=self.account.pk).update(**values)
            self.account.refresh_from_db()
            with self.assertRaises(ValidationError):
                self.run_return()
        seller, _ = self.create_seller_stack(self.customer, self.order.city, 2)
        self.account.seller = seller
        self.account.type = 'bank'
        self.account.is_active = True
        self.account.save()
        with self.assertRaises(ValidationError):
            self.run_return()

    def test_unissued_units_and_units_from_other_orders_are_rejected(self):
        self.order.fulfillment_units.filter(pk=self.units[1].pk).update(status=S.CREATED)
        with self.assertRaises(ValidationError):
            self.run_return()
        self.assertEqual(self.order.fulfillment_units.get(pk=self.units[0].pk).status, S.ISSUED)
        with self.assertRaises(ValidationError):
            self.run_return(unit_ids=[self.units[0].pk, 999999999])

    def test_yookassa_is_pending_until_confirmation_and_then_records_partial_amounts(self):
        FinanceAccount.objects.create(name='Эквайринг', type='acquiring', seller=self.order.seller)
        self.payment.provider = 'yookassa'
        self.payment.provider_payment_id = 'yk-123'
        self.payment.save()
        with patch('payment.tasks.process_refund_task.delay'):
            refund = self.run_return(money_action='yookassa')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 0)
        self.assertEqual(refund.unit_amounts, {str(self.units[0].pk): 751, str(self.units[1].pk): 750})
        self.assertEqual([row['amount']['value'] for row in refund.receipt_items], ['751.00', '750.00'])
        self.assertEqual(refund.status, 'pending')
        self.assertFalse(FinanceOperation.objects.exists())
        with self.assertRaises(ValidationError):
            self.run_return(state='keep', money_action='yookassa', request_key=str(uuid.uuid4()))
        result = ProviderRefundResult('rf-123', 'succeeded', 'yk-123', 1501)
        apply_refund_result(refund.pk, result)
        apply_refund_result(refund.pk, result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1501)
        self.assertEqual(FinanceOperation.objects.count(), 1)

    def test_one_ruble_across_multiple_units_keeps_exact_total(self):
        amounts = allocate_refund(self.units, 1)
        self.assertEqual(sum(amounts.values()), 1)
        self.run_return(amount=1)
        self.assertEqual(sum(self.order.fulfillment_units.values_list('customer_refunded_amount', flat=True)), 1)

    def test_order_cancellation_refunds_remainder_of_partially_refunded_units(self):
        self.payment.provider = 'yookassa'
        self.payment.provider_payment_id = 'yk-123'
        self.payment.save()
        with patch('payment.tasks.process_refund_task.delay'):
            refund = self.run_return(money_action='yookassa')
        apply_refund_result(refund.pk, ProviderRefundResult('partial-1', 'succeeded', 'yk-123', 1501))
        with patch('payment.tasks.process_refund_task.delay'):
            refund_yookassa_payments_for_canceled_order(self.order)
        remainder = PaymentRefund.objects.exclude(pk=refund.pk).get()
        self.assertEqual(remainder.amount, 499)
        self.assertEqual(remainder.unit_amounts, {str(self.units[0].pk): 249, str(self.units[1].pk): 250})
        apply_refund_result(remainder.pk, ProviderRefundResult('remaining-1', 'succeeded', 'yk-123', 499))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 2000)
        self.assertEqual(
            list(self.order.fulfillment_units.values_list('customer_refunded_amount', flat=True)), [1000, 1000]
        )

    def test_manager_cannot_create_return_or_record_money(self):
        with self.assertRaises(PermissionDenied):
            self.run_return(user=self.owner)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url, secure=True).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.post_data(), secure=True).status_code, 403)

    def test_form_renders_and_records_external_return(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Товар можно не возвращать')
        self.assertContains(response, 'return-balances')
        response = self.client.post(self.url, self.post_data(), secure=True)
        self.assertEqual(response.status_code, 302)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1501)

    def test_form_retains_validation_errors_without_mutating_order(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, self.post_data(reference='', account=''), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Заполните для возврата денег')
        self.assertFalse(PaymentRefund.objects.exists())
        self.assertEqual(set(self.order.fulfillment_units.values_list('status', flat=True)), {S.ISSUED})

    def test_return_buttons_render_on_order_and_payment(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin:order_order_change', args=(self.order.pk,)), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Оформить возврат')
        response = self.client.get(reverse('admin:payment_orderpayment_change', args=(self.payment.pk,)), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Зафиксировать внешний возврат')

    def test_hard_delete_handles_linked_refund_finance_operation(self):
        self.run_return()
        hard_delete_orders([self.order.pk])
        self.assertFalse(PaymentRefund.objects.exists())
        self.assertFalse(FinanceOperation.objects.exists())


class ConcurrentCustomerReturnTests(FulfillmentTestMixin, TransactionTestCase):
    setUp = CustomerReturnTests.setUp
    run_return = CustomerReturnTests.run_return

    def submit_concurrently(self, keys):
        barrier = Barrier(2)

        def submit(key):
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                return self.run_return(request_key=key).pk
            except ValidationError:
                return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, key) for key in keys]
            return [future.result(timeout=30) for future in futures]

    def test_simultaneous_duplicate_submissions_record_one_refund(self):
        results = self.submit_concurrently([self.key, self.key])
        self.assertEqual(results[0], results[1])
        self.assertIsNotNone(results[0])
        self.assertEqual(PaymentRefund.objects.count(), 1)
        self.assertEqual(CashFlow.objects.count(), 1)

    def test_simultaneous_distinct_submissions_cannot_exceed_remaining_cost(self):
        results = self.submit_concurrently([self.key, str(uuid.uuid4())])
        self.assertEqual(sum(value is not None for value in results), 1)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.refunded_amount, 1501)
        self.assertEqual(PaymentRefund.objects.count(), 1)
