import logging

import asyncio

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from aiogram import Bot
from pydantic import ValidationError
from asgiref.sync import sync_to_async
from aiogram.types import Update
from aiogram.methods import TelegramMethod
from aiogram.utils.serialization import deserialize_telegram_object
from aiogram.client.session.aiohttp import AiohttpSession

from utils.telegram import get_webhook_secret_token
from common.webhooks import has_webhook_secret, WebhookPayloadError, parse_webhook_payload

from .bot import build_dispatcher


logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
async def telegram_webhook(request):
    """Обрабатываем Telegram update в текущем запросе и закрываем async-сессию при любом исходе"""
    if not settings.TELEGRAM_BOT_TOKEN:
        return JsonResponse({'detail': 'Telegram integration is disabled'}, status=503)
    if not has_webhook_secret(
        request,
        header='X-Telegram-Bot-Api-Secret-Token',
        expected=get_webhook_secret_token(),
    ):
        return JsonResponse({'detail': 'Forbidden'}, status=403)
    try:
        payload = parse_webhook_payload(request)
        update = Update.model_validate(payload)
    except WebhookPayloadError, ValidationError:
        return JsonResponse({'detail': 'Invalid update'}, status=400)

    proxy = settings.TELEGRAM_PROXY_URL or None
    if proxy and proxy.startswith('socks5h://'):
        proxy = proxy.replace('socks5h://', 'socks5://', 1)
    session = AiohttpSession(proxy=proxy, timeout=20)
    dispatcher = build_dispatcher()
    try:
        async with Bot(settings.TELEGRAM_BOT_TOKEN, session=session).context() as bot:
            async with asyncio.timeout(25):
                result = await dispatcher.feed_update(bot, update)
                if isinstance(result, TelegramMethod):
                    reply = deserialize_telegram_object(result, default=bot.default)
                    if reply.files:
                        await bot(result)
                    else:
                        return JsonResponse(reply.data)
                return JsonResponse({'status': 'ok'})
    except Exception as error:
        # Обработчики логов могут синхронно отправлять email и Telegram-уведомления
        await sync_to_async(logger.error, thread_sensitive=False)(
            'Telegram webhook processing failed',
            exc_info=(type(error), error, error.__traceback__),
        )
        return JsonResponse({'detail': 'Webhook processing failed'}, status=503)
    finally:
        await dispatcher.storage.close()
