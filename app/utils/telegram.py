# FIXME: уведомления о заказе нужно полностью переделать

import logging

import hmac
import hashlib

from html import escape

from django.conf import settings
from django.urls import reverse

from constance import config

from telebot import types, TeleBot, apihelper
from telebot.storage import StateRedisStorage


logger = logging.getLogger(__name__)


def get_webhook_secret_token() -> str:
    """Генерирует секрет Telegram webhook из токена бота и SECRET_KEY проекта"""

    return hmac.new(
        key=settings.SECRET_KEY.encode(),
        msg=settings.TELEGRAM_BOT_TOKEN.encode(),
        digestmod=hashlib.sha256,
    ).hexdigest()


# Если токен не задан, интеграция с Telegram отключена: bot остаётся None,
# отправка сообщений превращается в no-op, webhook-контроллер отвечает ошибкой.
bot: TeleBot | None = None
state_storage: StateRedisStorage | None = None

if settings.TELEGRAM_BOT_TOKEN:
    try:
        if settings.TELEGRAM_PROXY:  # Если есть прокси, работаем с телеграм через них
            apihelper.proxy = settings.TELEGRAM_PROXY

        state_storage = StateRedisStorage()
        bot = TeleBot(
            token=settings.TELEGRAM_BOT_TOKEN,
            state_storage=state_storage,
            use_class_middlewares=True,
            threaded=False,
        )
    except Exception as exc:  # pragma: no cover - optional integration
        logger.exception(f'Ошибка при инициализаций Telegram бота: {exc}')
        state_storage = None
        bot = None


def send_telegram_message(*args, **kwargs):
    if settings.TESTING:
        return None

    if bot is None:
        return None

    try:
        message = bot.send_message(*args, **kwargs)
    except Exception:  # pragma: no cover - network integration
        # Временно отключаем отправку ошибок в телеграм пока не сделаем прокси, или не поменяем страну
        # logger.exception(f'Ошибка при отправке сообщения в Telegram: {error}')
        return None

    return message


def send_to_log(text: str, **kwargs):
    """Отправка сообщения в thread логов"""

    return send_telegram_message(
        chat_id=config.TELEGRAM_MAIN_CHAT_ID,
        message_thread_id=config.TELEGRAM_LOGS_THREAD_ID,
        text=text,
        **kwargs,
    )


def send_to_calls(text: str, **kwargs):
    """Отправка сообщения в thread логов"""

    return send_telegram_message(
        chat_id=config.TELEGRAM_MAIN_CHAT_ID,
        message_thread_id=config.TELEGRAM_CALLS_THREAD_ID,
        text=text,
        **kwargs,
    )


def send_to_error(text: str, *, rich_html: str | None = None, **kwargs):
    """Отправка сообщения в thread ошибок"""

    if settings.TESTING or bot is None:
        return None

    destination = {
        'chat_id': config.TELEGRAM_MAIN_CHAT_ID,
        'message_thread_id': config.TELEGRAM_ERRORS_THREAD_ID,
    }
    if not kwargs:
        try:
            rich_message = types.InputRichMessage(
                html=rich_html or f'<h3>Ошибка</h3><pre>{escape(text[:4096])}</pre>',
                skip_entity_detection=True,
            )
            return bot.send_rich_message(**destination, rich_message=rich_message)
        except apihelper.ApiTelegramException as exc:
            if exc.error_code not in {400, 404}:
                return None
        except Exception:  # pragma: no cover - network integration
            return None

    return send_telegram_message(**destination, text=text[:4096], **kwargs)


def send_to_chat(text: str, **kwargs):
    """Отправка уведомления из чатов в отдельную тему"""

    return send_telegram_message(
        chat_id=config.TELEGRAM_MAIN_CHAT_ID,
        message_thread_id=config.TELEGRAM_CHATS_THREAD_ID,
        text=text,
        **kwargs,
    )


def send_message_to_developer(text: str, **kwargs):
    """Отправка сообщения разработчику"""

    return send_telegram_message(chat_id=450373265, text=text, **kwargs)


def send_order_notification(order):
    """Отправляет сведения об оформленном заказе в тему заказов"""

    lines = [
        f'Новый заказ №{order.number}',
        f'Продавец: {order.seller.name}',
        f'Город: {order.city.name}',
        f'Получение: {order.get_delivery_method_display()}',
        f'Итого: {order.total_snapshot} ₽',
        'Товары:',
    ]
    lines.extend(
        f'• {item.product.name} × {item.quantity} — {item.line_total} ₽'
        for item in order.items.select_related('product')
    )
    admin_path = reverse('admin:order_order_change', args=[order.pk])
    admin_url = f'https://{settings.DOMAIN}{admin_path}'
    body = '\n'.join(lines)
    limit = 4096 - len(admin_url) - len('\n…\n')
    if len(body) > limit:
        body = body[:limit] + '\n…'
    return send_telegram_message(
        chat_id=config.TELEGRAM_MAIN_CHAT_ID,
        message_thread_id=config.TELEGRAM_ORDERS_THREAD_ID,
        text=f'{body}\n{admin_url}',
    )
