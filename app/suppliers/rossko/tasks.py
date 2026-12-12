from celery import shared_task

from etl.services import enqueue_registered_etl


@shared_task(ignore_result=True)
def publish_catalog_from_schedule_task():
    """Ставит ежедневную публикацию Rossko через общий launcher, чтобы журнал и lock совпадали с ручным запуском"""

    enqueue_registered_etl(
        slug='RosskoCatalogPublishETL',
        parameters={},
        wrapper_kwargs={
            'log_level': 'INFO',
            'logging_extra': False,
        },
    )
