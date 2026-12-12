from django.core.management import call_command

from celery import shared_task
from celery.utils.log import get_task_logger

from common.locks import LockNotAcquiredError


logger = get_task_logger(__name__)


def _publish_product_feed(command: str):
    try:
        call_command(command, publish=True)
    except LockNotAcquiredError:
        logger.info('Выгрузка %s уже выполняется', command)


@shared_task(ignore_result=True)
def publish_yandex_product_feed():
    _publish_product_feed('export_yandex_products')


@shared_task(ignore_result=True)
def publish_google_product_feed():
    _publish_product_feed('export_google_products')
