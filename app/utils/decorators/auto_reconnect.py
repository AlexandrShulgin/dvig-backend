from functools import wraps

from django.db import connection, OperationalError

from tenacity import retry, wait_fixed, stop_after_attempt, retry_if_exception_type


def auto_reconnect(retries: int = 5, delay: int = 1):
    """
    Переподключает Django к БД при OperationalError, вызванной разрывом соединения.
    Подходит для долгих management-команд и фоновых задач.
    """

    def decorator(func):
        @retry(
            retry=retry_if_exception_type(OperationalError),
            stop=stop_after_attempt(retries + 1),
            wait=wait_fixed(delay),
            before=lambda _: connection.close_if_unusable_or_obsolete(),
            before_sleep=lambda _: connection.close(),
            reraise=True,
        )
        @wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)

        return wrapper

    return decorator
