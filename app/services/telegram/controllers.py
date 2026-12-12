import logging

import hmac

from django.conf import settings
from django.views.decorators.csrf import csrf_exempt

from utils.telegram import bot, send_to_log, send_to_error, get_webhook_secret_token
from common.exceptions import APIError

from ninja_extra import route, api_controller
from ninja.security import django_auth

from telebot import types


logger = logging.getLogger(__name__)


@api_controller('/telegram', tags=['telegram'])
class TelegramWebhookController:
    """Контроллер для работы с вебхуком Telegram"""

    @route.post(
        path='/webhook/register',
        response={200: dict, 403: dict, 503: dict},
        summary='Установить вебхук',
        auth=django_auth,
    )
    def set_webhook(self, request):
        """POST-запрос для обновления URL вебхука Telegram"""

        if not (request.user.is_authenticated and request.user.is_superuser):
            raise APIError(message='Forbidden', status_code=403)

        if bot is None:
            raise APIError(message='Telegram integration is disabled', status_code=503)

        response = bot.set_webhook(
            url=f'https://{settings.DOMAIN}/webhooks/telegram/',
            secret_token=get_webhook_secret_token(),
            allowed_updates=['message'],
        )
        logger.info(f'Updated webhook url request: {response}')

        send_to_log(text='Обновили webhook!')

        return 200, {'detail': 'Webhook updated', 'result': response}

    @route.post(path='/webhook', response={200: dict, 403: dict, 500: dict}, summary='Принять обновление от Telegram')
    @csrf_exempt
    def handle_webhook(self, request):
        """POST-запрос с обновлением от Telegram"""

        if bot is None:
            raise APIError(
                message='Telegram integration is disabled',
                status_code=503,
                code='telegram_unavailable',
            )

        # X-Telegram-Bot-Api-Secret-Token
        secret_token = request.headers.get('x-telegram-bot-api-secret-token', '')
        if not hmac.compare_digest(secret_token, get_webhook_secret_token()):
            raise APIError(message='Forbidden', status_code=403)

        json_string: str | None = None
        try:
            json_string: str = request.body.decode('utf-8')
            update: types.Update = types.Update.de_json(json_string=json_string)
            bot.process_new_updates(updates=[update])
        except Exception as error:
            send_to_error(text=f'Ошибка при обработке webhook: {type(error)} {error!s}\n\nДанные:\n```{json_string}```')
            raise APIError(
                message='Не удалось обработать Telegram webhook',
                status_code=500,
                code='telegram_webhook_error',
            ) from error

        return 200, {'status': 'ok'}


def start_or_help_commands(message: types.Message):
    bot.send_message(chat_id=message.chat.id, text='Я работаю, а ты?')


def id_command(message: types.Message):
    bot.send_message(
        chat_id=message.chat.id,
        message_thread_id=message.message_thread_id,
        text=f'Твои ID: {message.from_user.id}\n\nID чата: {message.chat.id}\nID треда: {message.message_thread_id}\n',
    )


if bot is not None:
    bot.message_handler(commands=['start', 'help'])(start_or_help_commands)
    bot.message_handler(commands=['id'])(id_command)
