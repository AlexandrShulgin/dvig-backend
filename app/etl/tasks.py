from datetime import timedelta

from django.utils import timezone

from celery import shared_task

from common.locks import LockNotAcquiredError

from .locks import etl_lock, ETL_LOCK_TIMEOUT
from .models import ETL, ETLStatus, TERMINAL_STATUSES
from .wrapper import ETLCancelledError
from .recovery import get_etl_lock_key, mark_interrupted_runs
from .registry import get_registered_etl


@shared_task(bind=True, ignore_result=True, max_retries=None)
def run_registered_etl(
    self,
    *,
    etl_id: int,
    slug: str,
    wrapper_kwargs: dict,
    parameters: dict,
):
    etl = ETL.objects.filter(pk=etl_id).first()
    if etl is None:
        return
    if etl.status in TERMINAL_STATUSES:
        return

    etl_cls = get_registered_etl(slug)

    try:
        lock_key = get_etl_lock_key(etl, etl_cls)
        with etl_lock(lock_key):
            mark_interrupted_runs(lock_key)
            etl.refresh_from_db(fields=['status'])
            if etl.status in TERMINAL_STATUSES:
                return

            wrapper = etl_cls(**wrapper_kwargs)
            wrapper.bind_etl_run(etl)
            restored_parameters = etl_cls.deserialize_run_parameters(parameters)
            wrapper.start_with_parameters(**restored_parameters)
    except LockNotAcquiredError as error:
        etl.refresh_from_db(fields=['status'])
        if etl.status == ETLStatus.NEW:
            etl.update_status(ETLStatus.WAITING)
        raise self.retry(exc=error, countdown=60) from error
    except ETLCancelledError:
        etl.refresh_from_db(fields=['status'])
        if etl.status != ETLStatus.CANCELLED:
            etl.update_status(ETLStatus.CANCELLED)
    except Exception:
        etl.refresh_from_db(fields=['status'])
        if etl.status not in TERMINAL_STATUSES:
            etl.update_status(ETLStatus.ERROR)
        raise


@shared_task(ignore_result=True)
def recover_interrupted_etls():
    """Помечает потерянные задачи ошибкой после освобождения их блокировок"""

    from .registry import get_registered_etls

    classes = {etl_cls.__name__: etl_cls for etl_cls in get_registered_etls().values()}
    runs = ETL.objects.filter(
        status=ETLStatus.IN_PROGRESS,
        celery_task_id__isnull=False,
        started_at__lt=timezone.now() - timedelta(seconds=ETL_LOCK_TIMEOUT),
    )
    checked_keys = set()
    for etl in runs:
        etl_cls = classes.get(etl.name)
        if etl_cls is None:
            continue
        lock_key = get_etl_lock_key(etl, etl_cls)
        if lock_key in checked_keys:
            continue
        checked_keys.add(lock_key)
        try:
            with etl_lock(lock_key):
                mark_interrupted_runs(lock_key)
        except LockNotAcquiredError:
            continue


@shared_task(ignore_result=True)
def delete_old_etls():
    now = timezone.now()
    ETL.objects.filter(status=ETLStatus.SUCCESS, finished_at__lte=now - timedelta(days=7)).delete()
    ETL.objects.filter(status=ETLStatus.CANCELLED, finished_at__lte=now - timedelta(days=14)).delete()
    ETL.objects.filter(status=ETLStatus.ERROR, finished_at__lte=now - timedelta(days=28)).delete()
    ETL.objects.filter(status=ETLStatus.PARTIAL, finished_at__lte=now - timedelta(days=28)).delete()
