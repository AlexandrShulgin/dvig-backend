from typing import Any

from enum import StrEnum
from functools import wraps
from collections.abc import Callable

from django.core.cache import cache

from common.locks import redis_lock, LockNotAcquiredError
from utils.hashing import get_hash

from ninja.responses import Response


class CacheKeyStrategy(StrEnum):
    FULL = 'full'  # method + path + user_id + GET-параметры
    PATH = 'path'  # method + path + user_id
    NONE = 'none'  # не кешировать


CacheKeyBuilder = Callable[..., str | None]


def normalize_query(value: str) -> str:
    return ' '.join(str(value).split())


def convert_sets(obj):
    if isinstance(obj, set):
        return list(obj)
    if isinstance(obj, dict):
        return {k: convert_sets(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [convert_sets(i) for i in obj]
    return obj


def make_path_cache_key(method: str, path: str, user_id: int | None = None) -> str:
    return f'api:{method.lower()}:{path}:{user_id or "all"}'


def make_full_cache_key(request, user_id: int | None, exclude_query_params: set[str]) -> str:
    query_items = tuple(
        (
            key,
            tuple(normalize_query(value) for value in request.GET.getlist(key)),
        )
        for key in sorted(request.GET.keys())
        if key not in exclude_query_params
    )

    return f'api:hash:{get_hash(data=(request.method, request.path, user_id, query_items))}'


def build_cache_key(
    *,
    request,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    user_id: int | None,
    static_key: str | None,
    key_strategy: CacheKeyStrategy | str | CacheKeyBuilder,
    exclude_query_params: set[str],
) -> str | None:
    if static_key:
        return static_key

    if callable(key_strategy):
        return key_strategy(
            request=request,
            args=args,
            kwargs=kwargs,
            user_id=user_id,
        )

    key_strategy = CacheKeyStrategy(key_strategy)

    if key_strategy == CacheKeyStrategy.NONE:
        return None

    if key_strategy == CacheKeyStrategy.PATH:
        return make_path_cache_key(
            method=request.method,
            path=request.path,
            user_id=user_id,
        )

    if key_strategy == CacheKeyStrategy.FULL:
        return make_full_cache_key(
            request=request,
            user_id=user_id,
            exclude_query_params=exclude_query_params,
        )

    raise ValueError(f'Unknown cache key strategy: {key_strategy}')


def cache_response(
    timeout: int = 60 * 15,
    vary_on_user: bool = False,
    key: str | None = None,
    key_strategy: CacheKeyStrategy | str | CacheKeyBuilder = CacheKeyStrategy.FULL,
    exclude_query_params: set[str] | None = None,
    stampede_protection: bool = False,
):
    """
    Декоратор для кеширования ответов API Django Ninja

    key_strategy:
    - 'full' - method + path + user_id + GET-параметры
    - 'path' - method + path + user_id
    - 'none' - не кешировать
    - callable - кастомное формирование ключа, может вернуть None для bypass

    Служебный параметр refresh исключается из ключа

    stampede_protection serializes cold-cache computation through Redis
    """

    exclude_query_params = exclude_query_params or {'refresh'}

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs) -> Response:
            request = args[0]

            refresh: bool = request.GET.get('refresh') in {'1', 'on', 'true', 'True'}
            user_id: int | None = getattr(request.user, 'id', None) if vary_on_user else 0

            cache_key = build_cache_key(
                request=request,
                args=args,
                kwargs=kwargs,
                user_id=user_id,
                static_key=key,
                key_strategy=key_strategy,
                exclude_query_params=exclude_query_params,
            )

            if cache_key is None:
                response: Response = func(*args, **kwargs)
                response['X-Cache'] = 'BYPASS'
                return response

            def build_response() -> Response:
                response: Response = func(*args, **kwargs)

                if response.status_code == 200:
                    response['X-Cache'] = 'REFRESH' if refresh else 'MISS'
                    response['X-Cache-Key'] = str(cache_key)
                    cache.set(key=cache_key, value=response, timeout=timeout)

                return response

            if not refresh:
                cached_response: Response | None = cache.get(key=cache_key)
                if cached_response is not None:
                    cached_response['X-Cache'] = 'HIT'
                    cached_response['X-Cache-Key'] = cache_key
                    return cached_response

            if not stampede_protection:
                if refresh:
                    cache.delete(key=cache_key)
                return build_response()

            try:
                with redis_lock(
                    f'cache-response:{cache_key}',
                    timeout=max(timeout, 60),
                    blocking=True,
                    blocking_timeout=60,
                ):
                    if refresh:
                        cache.delete(key=cache_key)
                    else:
                        cached_response = cache.get(key=cache_key)
                        if cached_response is not None:
                            cached_response['X-Cache'] = 'HIT'
                            cached_response['X-Cache-Key'] = cache_key
                            return cached_response

                    return build_response()
            except LockNotAcquiredError:
                return build_response()

        return wrapper

    return decorator
