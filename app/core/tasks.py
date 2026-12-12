import logging

from celery import shared_task

from core.services.shopping import cleanup_expired_shared_carts, cleanup_guest_shopping_state

from django_mailbox.models import Mailbox


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def cleanup_guest_shopping_state_task():
    cleanup_guest_shopping_state()


@shared_task(ignore_result=True)
def cleanup_expired_shared_carts_task():
    cleaned_count = cleanup_expired_shared_carts()
    logger.info('Удалено истёкших общих корзин: %s', cleaned_count)


@shared_task(ignore_result=True)
def send_staff_news_task(news_id: int) -> None:
    from core.services.staff_news import send_staff_news

    send_staff_news(news_id)


@shared_task(ignore_result=True)
def receiving_messages_from_mailbox_task():
    for mailbox in Mailbox.objects.filter(active=True):
        try:
            new_mails = list(mailbox.get_new_mail())
            logger.info(f'Получили {len(new_mails)} новых сообщений из {mailbox.name}')
        except Exception as error:
            logger.exception(f'Не удалось загрузить новые сообщения из {mailbox.name}: {error}')


@shared_task(ignore_result=True)
def process_incoming_mail_task(*, message_id: int):
    """Передаёт обработку письма из синхронного signal в Celery, чтобы получение почты не блокировалось"""

    from core.services.mail_imports import process_incoming_message

    process_incoming_message(message_id)


@shared_task(ignore_result=True)
def cleanup_mail_import_files_task():
    """Запускает retention-очистку по расписанию, чтобы временные прайсы не оставались в storage навсегда"""

    from core.services.mail_imports import cleanup_mail_import_files

    cleaned_count = cleanup_mail_import_files()
    logger.info('Удалено файлов почтовых импортов: %s', cleaned_count)
