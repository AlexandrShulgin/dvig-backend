import json
import asyncio

from unittest.mock import patch, AsyncMock

from django.test import AsyncClient, SimpleTestCase, override_settings

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from utils.telegram import get_webhook_secret_token


@override_settings(SECRET_KEY='secret', TELEGRAM_BOT_TOKEN='123456:test-token', TELEGRAM_PROXY_URL=None)
class AsyncTelegramWebhookTests(SimpleTestCase):
    def setUp(self):
        self.client = AsyncClient(enforce_csrf_checks=True)

    async def post_update(self, payload, *, secret=None):
        return await self.client.post(
            '/webhooks/telegram/',
            data=json.dumps(payload),
            content_type='application/json',
            secure=True,
            headers={'X-Telegram-Bot-Api-Secret-Token': secret or get_webhook_secret_token()},
        )

    async def test_start_replies_into_webhook_without_network_and_closes_session(self):
        update = {
            'update_id': 1,
            'message': {
                'message_id': 1,
                'date': 1,
                'chat': {'id': 42, 'type': 'private'},
                'from': {'id': 42, 'is_bot': False, 'first_name': 'Test'},
                'text': '/start',
                'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}],
            },
        }
        with (
            patch.object(AiohttpSession, 'close', new_callable=AsyncMock) as close,
            patch.object(Bot, '__call__', new_callable=AsyncMock) as api_call,
        ):
            response = await self.post_update(update)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['method'], 'sendMessage')
        self.assertEqual(response.json()['chat_id'], 42)
        self.assertEqual(response.json()['text'], 'Я работаю, а ты?')
        api_call.assert_not_awaited()
        close.assert_awaited_once()

    async def test_admin_commands_check_permissions_and_preserve_thread(self):
        update = {
            'update_id': 9,
            'message': {
                'message_id': 1,
                'date': 1,
                'chat': {'id': -100, 'type': 'supergroup', 'title': 'Test'},
                'from': {'id': 42, 'is_bot': False, 'first_name': 'Test'},
                'message_thread_id': 1251,
                'text': '/order 123',
                'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}],
            },
        }
        with (
            patch('services.telegram.commands.is_admin', return_value=False),
            patch('services.telegram.commands.order_details') as lookup,
        ):
            response = await self.post_update(update)
        self.assertEqual(response.json()['text'], 'Доступ запрещён')
        self.assertEqual(response.json()['message_thread_id'], 1251)
        lookup.assert_not_called()

        with (
            patch('services.telegram.commands.is_admin', return_value=True),
            patch('services.telegram.commands.order_details', return_value='Заказ №123') as lookup,
        ):
            response = await self.post_update(update)
        self.assertEqual(response.json()['text'], 'Заказ №123')
        lookup.assert_called_once_with('123')

    async def test_unknown_update_is_acknowledged(self):
        response = await self.post_update(
            {
                'update_id': 2,
                'message': {'message_id': 2, 'date': 1, 'chat': {'id': 42, 'type': 'private'}, 'text': 'Hello'},
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok'})

    async def test_wrong_secret_does_not_construct_dispatcher(self):
        with patch('services.telegram.views.build_dispatcher') as build:
            response = await self.post_update({'update_id': 1}, secret='wrong')
        self.assertEqual(response.status_code, 403)
        build.assert_not_called()

    async def test_non_ascii_secret_is_rejected_without_server_error(self):
        response = await self.post_update({'update_id': 1}, secret='é')
        self.assertEqual(response.status_code, 403)

    async def test_invalid_payloads_do_not_construct_dispatcher(self):
        for payload in ([], {}, {'update_id': 'not-an-id'}):
            with self.subTest(payload=payload), patch('services.telegram.views.build_dispatcher') as build:
                response = await self.post_update(payload)
                self.assertEqual(response.status_code, 400)
                build.assert_not_called()

    @override_settings(TELEGRAM_BOT_TOKEN='')
    async def test_disabled_bot_returns_service_unavailable(self):
        response = await self.post_update({'update_id': 1})
        self.assertEqual(response.status_code, 503)

    async def test_get_is_not_allowed(self):
        response = await self.client.get('/webhooks/telegram/', secure=True)
        self.assertEqual(response.status_code, 405)

    async def test_dispatch_error_returns_retryable_failure_and_closes_session(self):
        with (
            patch('services.telegram.bot.Dispatcher.feed_update', new_callable=AsyncMock, side_effect=RuntimeError),
            patch.object(AiohttpSession, 'close', new_callable=AsyncMock) as close,
            patch('services.telegram.views.logger.error') as log_error,
        ):
            response = await self.post_update({'update_id': 1})
        self.assertEqual(response.status_code, 503)
        close.assert_awaited_once()
        log_error.assert_called_once()

    async def test_cancel_propagates_and_closes_session(self):
        with (
            patch(
                'services.telegram.bot.Dispatcher.feed_update',
                new_callable=AsyncMock,
                side_effect=asyncio.CancelledError,
            ),
            patch.object(AiohttpSession, 'close', new_callable=AsyncMock) as close,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.post_update({'update_id': 1})
        close.assert_awaited_once()
