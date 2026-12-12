from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from requests.exceptions import ReadTimeout

from payment.base import PaymentProviderError
from payment.providers import YooKassaProvider


@override_settings(YOOKASSA_SHOP_ID='test-shop', YOOKASSA_SECRET_KEY='test-key')
class PaymentStatusTransportTests(SimpleTestCase):
    @patch('payment.providers.logger')
    @patch('requests.get', side_effect=ReadTimeout('Provider timed out'))
    def test_timeout_preserves_original_cause(self, get, logger):
        with self.assertRaises(PaymentProviderError) as raised:
            YooKassaProvider().fetch_payment('payment-id')
        self.assertIsInstance(raised.exception.__cause__, ReadTimeout)
        get.assert_called_once_with(
            'https://api.yookassa.ru/v3/payments/payment-id',
            auth=('test-shop', 'test-key'),
            timeout=(10, 30),
        )

    @patch('yookassa.domain.response.PaymentResponse')
    @patch('requests.get')
    def test_success_retains_sdk_response_mapping(self, get, response_type):
        response = get.return_value.__enter__.return_value
        response.json.return_value = {'id': 'payment-id'}
        response_type.return_value = SimpleNamespace(
            id='payment-id',
            status='succeeded',
            paid=True,
            amount=SimpleNamespace(value='2000.00'),
            metadata={'order': '1'},
        )
        state = YooKassaProvider().fetch_payment('payment-id')
        response.raise_for_status.assert_called_once()
        response_type.assert_called_once_with({'id': 'payment-id'})
        self.assertEqual((state.provider_payment_id, state.amount, state.paid), ('payment-id', 2000, True))
        self.assertEqual(state.metadata, {'order': '1'})
