from django.db import transaction

from .models import ETL, ETLStatus
from .registry import get_registered_etls


def get_etl_lock_key(etl, etl_cls):
    return etl_cls.concurrency_key or f'etl:run:{etl.pk}'


def get_runs_for_lock(lock_key):
    """Находит запуски с общей блокировкой независимо от класса ETL и склада"""

    if lock_key.startswith('etl:run:'):
        return ETL.objects.filter(pk=int(lock_key.removeprefix('etl:run:')))
    names = {etl_cls.__name__ for etl_cls in get_registered_etls().values() if etl_cls.concurrency_key == lock_key}
    return ETL.objects.filter(name__in=names)


def mark_interrupted_runs(lock_key):
    """Фиксирует прерванные запуски только под захваченной блокировкой ETL"""

    with transaction.atomic():
        runs = (
            get_runs_for_lock(lock_key)
            .select_for_update()
            .filter(status=ETLStatus.IN_PROGRESS, celery_task_id__isnull=False)
        )
        for etl in runs:
            etl.update_status(ETLStatus.ERROR)
            for step in etl.steps.filter(status=ETLStatus.IN_PROGRESS):
                step.add_log('ETL прервана: процесс потерял блокировку или был остановлен')
                step.update_status(ETLStatus.ERROR)
