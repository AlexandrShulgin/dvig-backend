import logging

from functools import partial

from django.db import transaction
from django.dispatch import receiver
from django.core.cache import cache
from django.contrib.auth.signals import user_logged_in

from dbbackup import signals as dbbackup_signals
from hijack.signals import hijack_ended, hijack_started
from constance.signals import config_updated

from utils.telegram import send_to_log
from project.constance import CONSTANCE_PUBLIC_KEYS, CONSTANCE_PUBLIC_CACHE_KEY
from core.services.shopping import merge_guest_shopping_state, SHOPPING_GUEST_SESSION_KEY

from django_mailbox.signals import message_received


logger = logging.getLogger(__name__)


@receiver(config_updated)
def constance_updated(sender, key, old_value, new_value, **kwargs):
    # Если ключ не изменился - пропускаем
    if old_value == new_value:
        return

    public_key = key.rsplit(':', 1)[-1]
    if public_key in CONSTANCE_PUBLIC_KEYS:
        cache.delete(CONSTANCE_PUBLIC_CACHE_KEY)

    if any(marker in key.upper() for marker in ('PASSWORD', 'TOKEN', 'SECRET', 'API_KEY')):
        text = f'Изменили в настройках ключ {key}'
    else:
        text = f'Изменили в настройках ключ {key} с {old_value} на {new_value}'

    logger.info(text)
    send_to_log(text)


@receiver(message_received)
def new_message_received(sender, message, **args):
    from .tasks import process_incoming_mail_task

    text: str = f'Новое сообщение {message.subject} на {message.mailbox.name}'

    logger.info(text)
    send_to_log(text)

    transaction.on_commit(partial(process_incoming_mail_task.delay, message_id=message.pk))


@receiver(dbbackup_signals.post_backup)
def notify_backup_complete(sender, database, filename, **kwargs):
    send_to_log(
        text=f'Резервное копирование базы данных завершено!\n\n'
        f'Резервная копия {database["NAME"]} успешно создана в {filename}'
    )


@receiver(dbbackup_signals.post_restore)
def notify_restore_complete(sender, database_name, filename, **kwargs):
    send_to_log(text=f'Восстановление базы данных завершено!\n\nУспешно восстановлен {database_name} из {filename}')


@receiver(hijack_started)
def print_hijack_started(sender, hijacker, hijacked, request, **kwargs):
    send_to_log(text=f'{hijacker} захватил {hijacked}')


@receiver(hijack_ended)
def print_hijack_ended(sender, hijacker, hijacked, request, **kwargs):
    send_to_log(text=f'{hijacker} отпустил {hijacked}')


@receiver(user_logged_in)
def merge_guest_shopping_state_after_login(sender, request, user, **kwargs):
    guest_key = request.session.get(SHOPPING_GUEST_SESSION_KEY)
    if not guest_key:
        return

    merge_guest_shopping_state(user=user, guest_key=guest_key)
    request.session.pop(SHOPPING_GUEST_SESSION_KEY, None)
    request.session.modified = True
