from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser

from .tasks import run_registered_etl
from .models import ETL, ETLStatus
from .registry import get_registered_etl


def enqueue_registered_etl(
    *,
    slug: str,
    wrapper_kwargs: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
    queued_by: AbstractBaseUser | None = None,
) -> ETL:
    """Создаёт журнал и ставит ETL в Celery единообразно для admin, почты и расписаний"""

    wrapper_kwargs = wrapper_kwargs or {}
    parameters = parameters or {}
    etl_cls = get_registered_etl(slug)
    run_parameters = {
        'wrapper_kwargs': wrapper_kwargs,
        'parameters': parameters,
    }
    wrapper = etl_cls(**wrapper_kwargs)
    etl_run = wrapper.create_etl_run(queued_by=queued_by, run_parameters=run_parameters)

    try:
        async_result = run_registered_etl.delay(
            etl_id=etl_run.pk,
            slug=slug,
            wrapper_kwargs=wrapper_kwargs,
            parameters=parameters,
        )
    except Exception:
        etl_run.update_status(ETLStatus.ERROR)
        raise

    etl_run.celery_task_id = async_result.id
    etl_run.save(update_fields=['celery_task_id', 'updated_at'])
    return etl_run
