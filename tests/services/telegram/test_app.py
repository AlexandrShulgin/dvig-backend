from unittest.mock import patch

from django.test import TestCase, RequestFactory, override_settings
from django.contrib.auth import get_user_model

from constance.test import override_config

from utils.telegram import send_to_chat, get_webhook_secret_token
from common.exceptions import APIError
from services.telegram.controllers import TelegramWebhookController


User = get_user_model()
TELEGRAM_UPDATE = '{"update_id":1}'


class FakeBot:
    def __init__(self):
        self.processed_updates = None
        self.webhook_kwargs = None

    def process_new_updates(self, updates):
        self.processed_updates = updates

    def set_webhook(self, **kwargs):
        self.webhook_kwargs = kwargs
        return True


@override_settings(SECRET_KEY='project-secret', TELEGRAM_BOT_TOKEN='123456:test-token', DOMAIN='example.test')
class TelegramWebhookTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.controller = TelegramWebhookController()

    def test_handle_webhook_rejects_request_without_secret_token(self):
        request = self.factory.post('/telegram/webhook', data=b'{}', content_type='application/json')

        with patch('services.telegram.controllers.bot', FakeBot()):
            with self.assertRaises(APIError) as error:
                self.controller.handle_webhook(request)

        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.code, 'permission_denied')
        self.assertEqual(error.exception.message, 'Forbidden')

    def test_handle_webhook_accepts_valid_secret_token(self):
        fake_bot = FakeBot()
        request = self.factory.post(
            '/telegram/webhook',
            data=TELEGRAM_UPDATE,
            content_type='application/json',
            HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=get_webhook_secret_token(),
        )

        with patch('services.telegram.controllers.bot', fake_bot):
            status, payload = self.controller.handle_webhook(request)

        self.assertEqual(status, 200)
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(len(fake_bot.processed_updates), 1)

    def test_set_webhook_sends_secret_token_to_telegram(self):
        fake_bot = FakeBot()
        request = self.factory.post('/telegram/webhook')
        request.user = User.objects.create_superuser(
            username='telegram-admin',
            email='telegram-admin@example.com',
            phone='+79990000991',
            password='password',
            first_name='Telegram',
            last_name='Admin',
        )

        with (
            patch('services.telegram.controllers.bot', fake_bot),
            patch('services.telegram.controllers.send_to_log'),
        ):
            status, payload = self.controller.set_webhook(request)

        self.assertEqual(status, 200)
        self.assertEqual(payload['result'], True)
        self.assertEqual(fake_bot.webhook_kwargs['url'], 'https://example.test/webhooks/telegram/')
        self.assertEqual(fake_bot.webhook_kwargs['secret_token'], get_webhook_secret_token())

    @override_config(TELEGRAM_MAIN_CHAT_ID=100, TELEGRAM_CHATS_THREAD_ID=200)
    @patch('utils.telegram.send_telegram_message')
    def test_chat_notifications_use_configured_topic(self, send_message):
        send_to_chat('Новое сообщение')

        send_message.assert_called_once_with(
            chat_id=100,
            message_thread_id=200,
            text='Новое сообщение',
        )
