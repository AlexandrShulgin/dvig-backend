from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.core.exceptions import ValidationError

from project.constance import CONSTANCE_CONFIG_FIELDSETS
from project.sms_backends import (
    SMSAeroBackend,
    send_sms_message,
    ConsoleSMSBackend,
    create_smsaero_client,
    DevTelegramSMSBackend,
)
from project.sms_templates import AuthSMSTemplateField, PickupSMSTemplateField


class SMSBackendTests(SimpleTestCase):
    def test_auth_template_field_requires_code_and_rejects_unknown_variables(self):
        field = AuthSMSTemplateField()
        self.assertEqual(field.clean('Код: {code}'), 'Код: {code}')
        for value in ('', 'Код', '{code} {phone}', '{code!r}', '{code} {', '{code} }'):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                field.clean(value)

    def test_auth_template_is_available_in_admin(self):
        from constance.forms import ConstanceForm

        self.assertIn('SMS_AUTH_TEMPLATE', CONSTANCE_CONFIG_FIELDSETS['Шаблоны SMS'])
        self.assertIsInstance(ConstanceForm(initial={}).fields['SMS_AUTH_TEMPLATE'], AuthSMSTemplateField)
        self.assertIsInstance(ConstanceForm(initial={}).fields['SMS_PICKUP_READY_TEMPLATE'], PickupSMSTemplateField)

    def test_auth_template_single_segment_limit_counts_code_and_emoji(self):
        field = AuthSMSTemplateField()
        field.clean('я' * 64 + '{code}')
        for text in ('я' * 65 + '{code}', 'я' * 63 + '😀{code}', '{code}' * 12):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                field.clean(text)

    def test_pickup_template_requires_both_variables(self):
        field = PickupSMSTemplateField()
        field.clean('Заказ {order_number}: {address}')
        for text in ('{order_number}', '{address}', '{order_number} {address} {name}'):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                field.clean(text)

    def test_signature_is_available_in_admin(self):
        self.assertIn('SMSAERO_SIGNATURE', CONSTANCE_CONFIG_FIELDSETS['SMSAero'])

    def test_development_backends_return_true(self):
        with patch('project.sms_backends.send_to_log'):
            for backend in (ConsoleSMSBackend(), DevTelegramSMSBackend()):
                with self.subTest(backend=type(backend).__name__):
                    self.assertIs(backend.send_message(phone='+79990000000', text='test'), True)

    def test_aero_returns_true_instead_of_provider_payload(self):
        with (
            patch('project.sms_backends.config') as config,
            patch('project.sms_backends.SmsAero') as api,
        ):
            config.SMSAERO_EMAIL = 'test@example.com'
            config.SMSAERO_API_KEY = 'test-key'
            config.SMSAERO_SIGNATURE = ''
            api.SIGNATURE = 'SMS Aero'
            api.return_value.send_sms.return_value = {'id': 1}

            self.assertIs(SMSAeroBackend().send_message(phone='+79990000000', text='test'), True)

            api.return_value.send_sms.assert_called_once_with(number=79990000000, text='test', sign='SMS Aero')

    def test_aero_uses_configured_signature(self):
        with patch('project.sms_backends.config') as config, patch('project.sms_backends.SmsAero') as api:
            config.SMSAERO_EMAIL = 'test@example.com'
            config.SMSAERO_API_KEY = 'test-key'
            config.SMSAERO_SIGNATURE = 'dvig.ru'

            SMSAeroBackend().send_message(phone='+79990000000', text='test')

            api.return_value.send_sms.assert_called_once_with(number=79990000000, text='test', sign='dvig.ru')

    @override_settings(SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_wrapper_preserves_backend_result(self):
        for result in (True, False):
            with (
                self.subTest(result=result),
                patch.object(ConsoleSMSBackend, 'send_message', return_value=result),
            ):
                self.assertIs(send_sms_message('+79990000000', 'test'), result)

    @override_settings(DEBUG=True, SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_successful_sms_is_copied_to_configured_telegram_thread(self):
        with (
            patch.object(ConsoleSMSBackend, 'send_message', return_value=True),
            patch('project.sms_backends.send_telegram_message') as send,
            patch('project.sms_backends.config') as config,
        ):
            config.TELEGRAM_MAIN_CHAT_ID = 100
            config.TELEGRAM_SMS_THREAD_ID = 1251
            self.assertTrue(send_sms_message('+79990000000', 'Код: 123456'))
            send.assert_called_once_with(
                chat_id=100, message_thread_id=1251, text='SMS отправлено\nНомер: +79990000000\nКод: 123456'
            )

    @override_settings(SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_sms_copy_disabled_without_debug(self):
        for debug, result in ((False, True), (False, False)):
            with (
                self.subTest(debug=debug, result=result),
                override_settings(DEBUG=debug),
                patch.object(ConsoleSMSBackend, 'send_message', return_value=result),
                patch('project.sms_backends.send_telegram_message') as send,
            ):
                self.assertIs(send_sms_message('+79990000000', 'test'), result)
                send.assert_not_called()

    @override_settings(DEBUG=True, SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_sms_backend_false_is_reported(self):
        with (
            patch.object(ConsoleSMSBackend, 'send_message', return_value=False),
            patch('project.sms_backends.config'),
            patch('project.sms_backends.send_telegram_message') as send,
        ):
            self.assertFalse(send_sms_message('+79990000000', 'test'))
            self.assertIn('SMS-бэкенд вернул False', send.call_args.kwargs['text'])

    @override_settings(DEBUG=True, SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_sms_backend_exception_is_reported_and_reraised(self):
        error = RuntimeError('provider unavailable')
        with (
            patch.object(ConsoleSMSBackend, 'send_message', side_effect=error),
            patch('project.sms_backends.config'),
            patch('project.sms_backends.send_telegram_message') as send,
            patch('project.sms_backends.logger'),
        ):
            with self.assertRaises(RuntimeError) as raised:
                send_sms_message('+79990000000', 'test')
            self.assertIs(raised.exception, error)
            self.assertIn('RuntimeError: provider unavailable', send.call_args.kwargs['text'])
            self.assertIn('Номер: +79990000000\ntest', send.call_args.kwargs['text'])

    @override_settings(DEBUG=True, SMS_BACKEND='project.sms_backends.ConsoleSMSBackend')
    def test_telegram_error_does_not_fail_sms(self):
        with (
            patch.object(ConsoleSMSBackend, 'send_message', return_value=True),
            patch('project.sms_backends.config'),
            patch('project.sms_backends.send_telegram_message', side_effect=RuntimeError('telegram error')),
            patch('project.sms_backends.logger') as logger,
        ):
            self.assertTrue(send_sms_message('+79990000000', 'test'))
            logger.exception.assert_called_once()

    def test_telegram_sms_thread_is_available_in_admin(self):
        self.assertIn('TELEGRAM_SMS_THREAD_ID', CONSTANCE_CONFIG_FIELDSETS['Telegram'])

    @override_settings(SMS_BACKEND='project.sms_backends.SMSAeroBackend')
    def test_provider_error_propagates(self):
        error = RuntimeError('provider rejected request')
        with (
            patch('project.sms_backends.config'),
            patch('project.sms_backends.SmsAero') as api,
            patch('project.sms_backends.logger'),
        ):
            api.return_value.send_sms.side_effect = error
            with self.assertRaises(RuntimeError) as raised:
                send_sms_message('+79990000000', 'test')
            self.assertIs(raised.exception, error)


class SMSAeroTransportTests(SimpleTestCase):
    def test_tls_error_never_retries_credentials_over_http(self):
        from smsaero import SmsAeroException
        from requests.exceptions import SSLError

        with patch('project.sms_backends.config') as config, patch('smsaero.validate_email'):
            config.SMSAERO_EMAIL = 'test@example.com'
            config.SMSAERO_API_KEY = 'x' * 32
            client = create_smsaero_client('dvig.ru')
        self.assertEqual(client.get_gate_urls(), ['@gate.smsaero.ru/v2/'])
        with patch.object(client._SmsAero__sess, 'post', side_effect=SSLError('TLS failure')) as post:
            with self.assertRaises(SmsAeroException):
                client.mobile_id_status(req_id=17)
        self.assertEqual(post.call_count, 1)
        self.assertTrue(post.call_args.args[0].startswith('https://'))
        self.assertEqual(post.call_args.kwargs['timeout'], 10)
