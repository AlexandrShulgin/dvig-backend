from django.db import transaction

from celery.signals import task_failure
from billiard.exceptions import WorkerLostError

from .models import ETL, ETLStatus


@task_failure.connect
def mark_lost_worker_etls(sender=None, task_id=None, exception=None, **kwargs):
    """Фиксирует потерю дочернего процесса из основного процесса Celery"""

    if not task_id or not isinstance(exception, WorkerLostError):
        return

    with transaction.atomic():
        runs = ETL.objects.select_for_update().filter(celery_task_id=task_id, status=ETLStatus.IN_PROGRESS)
        for etl in runs:
            etl.update_status(ETLStatus.ERROR)
            for step in etl.steps.filter(status=ETLStatus.IN_PROGRESS):
                step.add_log(f'Процесс worker аварийно завершён: {exception}')
                step.update_status(ETLStatus.ERROR)
