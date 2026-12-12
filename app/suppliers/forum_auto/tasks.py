from celery import shared_task

from etl.services import enqueue_registered_etl


@shared_task(ignore_result=True)
def refresh_catalog_images_task():
    """Ставит обновление новых и устаревших фотографий ForumAuto в очередь ETL"""

    enqueue_registered_etl(
        slug='ForumAutoImagesETL',
        parameters={},
        wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
    )
