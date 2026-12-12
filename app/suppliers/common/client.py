import time

from contextlib import contextmanager
from collections.abc import Generator

from constance import config
from django_redis import get_redis_connection

from common.locks import redis_lock


@contextmanager
def supplier_rate_limit(
    supplier_code: str,
    *,
    min_interval: float = 1.0,
    scope: str = 'api',
    lock_timeout: int = 60,
    wait_timeout: int = 30,
    redis_alias: str = 'default',
) -> Generator[None]:
    """Распределённый rate-limit вызовов API поставщика.

    Блокирующий redis-lock сериализует вызовы между процессами (web, воркеры,
    beat), а timestamp последнего вызова в Redis выдерживает минимальный
    интервал между запросами. Используется вместо выделенной Celery-очереди.

    with supplier_rate_limit('autotrade', min_interval=1.0):
        client.getStocksAndPrices(...)

    Для вызовов без интервала, но с сериализацией (например, оформление
    заказа через серверную корзину поставщика) укажи min_interval=0
    и отдельный scope:

    with supplier_rate_limit('autotrade', min_interval=0, scope='order'):
        ...
    """

    lock_key = f'supplier:{supplier_code}:{scope}'
    last_call_key = f'supplier-last-call:{supplier_code}:{scope}'

    with redis_lock(lock_key, timeout=lock_timeout, blocking=True, blocking_timeout=wait_timeout):
        if min_interval > 0:
            redis = get_redis_connection(redis_alias)
            last_call_raw = redis.get(last_call_key)
            if last_call_raw is not None:
                elapsed = time.time() - float(last_call_raw)
                if 0 <= elapsed < min_interval:
                    time.sleep(min_interval - elapsed)

        if min_interval > 0:
            redis.set(last_call_key, str(time.time()), ex=max(int(min_interval * 10), 60))
        yield


class BaseClient:
    """Базовый клиент для работы парсера"""

    @staticmethod
    def get_proxy() -> str | None:
        """Получение прокси для работы"""

        host: str | None = config.PROXY_HOST
        port: int = config.PROXY_PORT
        user: str | None = config.PROXY_USER
        password: str | None = config.PROXY_PASSWORD

        if all([host, port, user, password]):
            return f'{config.PROXY_TYPE}://{user}:{password}@{host}:{port}'

        return None
