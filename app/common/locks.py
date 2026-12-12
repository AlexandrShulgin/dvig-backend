import logging

from functools import wraps
from contextlib import contextmanager
from collections.abc import Generator

from django_redis import get_redis_connection


logger = logging.getLogger(__name__)


class LockNotAcquiredError(Exception):
    """Генерируется, когда не удаётся получить блокировку"""


def delete_redis_locks(
    lock_keys: set[str],
    *,
    key_prefix: str = 'lock',
    redis_alias: str = 'default',
) -> int:
    """Принудительно удаляет Redis-блокировки"""

    keys = [f'{key_prefix}:{lock_key}' for lock_key in sorted(lock_keys) if lock_key]
    return get_redis_connection(redis_alias).delete(*keys) if keys else 0


@contextmanager
def redis_lock(
    lock_key: str,
    *,
    timeout: int = 60 * 30,
    blocking: bool = False,
    blocking_timeout: int | None = None,
    key_prefix: str = 'lock',
    redis_alias: str = 'default',
) -> Generator[None]:
    """
    Redis lock

    with redis_lock('price-import', timeout=60 * 60):
        import_prices()
    """

    full_lock_key = f'{key_prefix}:{lock_key}'

    redis = get_redis_connection(redis_alias)

    lock_instance = redis.lock(
        name=full_lock_key,
        timeout=timeout,
        blocking=blocking,
        blocking_timeout=blocking_timeout,
    )

    acquired = lock_instance.acquire()

    if not acquired:
        raise LockNotAcquiredError(f'Could not acquire lock: {full_lock_key}')

    try:
        yield
    finally:
        try:
            lock_instance.release()
        except Exception as error:
            logger.exception(msg=f'Could not release Redis lock: {full_lock_key} - {error}')


def with_redis_lock(
    lock_key: str,
    *,
    timeout: int = 60 * 30,
    blocking: bool = False,
    blocking_timeout: int | None = None,
):
    """
    Декоратор для блокировки

    @with_redis_lock('supplier:sync', timeout=60 * 30)
    def sync_suppliers():
        ...
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            with redis_lock(
                lock_key,
                timeout=timeout,
                blocking=blocking,
                blocking_timeout=blocking_timeout,
            ):
                return func(*args, **kwargs)

        return wrapper

    return decorator


def with_dynamic_redis_lock(
    key_builder,
    *,
    timeout: int = 60 * 30,
    blocking: bool = False,
    blocking_timeout: int | None = None,
):
    """
    Блокировка для задач в celery

    @with_dynamic_redis_lock(
        lambda supplier_id: f'supplier:sync:{supplier_id}',
        timeout=60 * 30,
    )
    def sync_supplier(supplier_id: int):
        ...
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            lock_key = key_builder(*args, **kwargs)

            with redis_lock(
                lock_key,
                timeout=timeout,
                blocking=blocking,
                blocking_timeout=blocking_timeout,
            ):
                return func(*args, **kwargs)

        return wrapper

    return decorator
