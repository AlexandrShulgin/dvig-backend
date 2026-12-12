"""Лёгкий rate limit для публичных страниц на кэше (Redis) + IP клиента.

Без внешних зависимостей: используем общий кэш проекта и `request.client_ip`
(его проставляет ClientIPMiddleware). Фиксированное окно: `limit` запросов
за `window` секунд на один IP и ключ.
"""

import functools

from django.shortcuts import render
from django.core.cache import cache


def _client_ip(request) -> str:
    ip = getattr(request, 'client_ip', None)
    if ip:
        return ip

    from ipware import get_client_ip

    client_ip, _ = get_client_ip(request)
    return client_ip or 'unknown'


def rate_limit(*, key: str, limit: int, window: int = 60):
    """Декоратор вью: не более `limit` запросов за `window` секунд с одного IP.

    При превышении возвращает HTTP 429.
    """

    def decorator(view_func):
        @functools.wraps(view_func)
        def wrapper(request, *args, **kwargs):
            cache_key: str = f'rl:{key}:{_client_ip(request)}'

            if cache.add(cache_key, value=1, timeout=window):
                current = 1
            else:
                try:
                    current = cache.incr(cache_key)
                except ValueError:
                    # Ключ истёк между add и incr — стартуем окно заново
                    cache.set(cache_key, value=1, timeout=window)
                    current = 1

            if current > limit:
                return render(request, '429.html', status=429)

            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator
