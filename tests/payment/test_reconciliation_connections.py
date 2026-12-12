from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from django.db import connection
from django.test import TransactionTestCase

from payment.base import PaymentProviderError
from payment.tasks import reconcile_payments_task


class ReconciliationConnectionTests(TransactionTestCase):
    def test_connection_closed_during_provider_call_is_reopened(self):
        self.check_connection_recovery(fail=False)

    def test_connection_is_reopened_after_provider_error(self):
        self.check_connection_recovery(fail=True)

    def check_connection_recovery(self, *, fail):
        payment = SimpleNamespace(pk=1, provider='yookassa', provider_payment_id='test')
        pending = MagicMock()
        pending.exclude.return_value.order_by.return_value.__getitem__.return_value = [payment]

        def fetch(_):
            connection.ensure_connection()
            connection.connection.close()
            if fail:
                raise PaymentProviderError('Provider timed out')
            return SimpleNamespace()

        def assert_connection(*args):
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
                self.assertEqual(cursor.fetchone(), (1,))

        with (
            patch('payment.tasks.OrderPayment') as payments,
            patch('payment.tasks.get_payment_provider') as provider,
            patch('payment.services.apply_provider_payment_state', side_effect=assert_connection) as apply,
            patch('payment.tasks.logger'),
        ):
            payments.objects.filter.side_effect = [MagicMock(), pending, MagicMock(), MagicMock()]
            provider.return_value.fetch_payment.side_effect = fetch
            reconcile_payments_task()
            self.assertEqual(apply.call_count, 0 if fail else 1)
            assert_connection()
