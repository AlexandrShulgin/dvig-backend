from typing import Any, Self

import logging

import time

from json import dumps
from hashlib import sha256
from pathlib import Path
from collections.abc import Mapping

from django.conf import settings

from httpx import (
    Client,
    Timeout,
    Response as HTTPXResponse,
    HTTPError,
)
from hishel import SqliteStorage

from suppliers.common.cache import SupplierCacheClient
from suppliers.common.client import supplier_rate_limit


logger = logging.getLogger(__name__)


HISHEL_CACHE_TTL = 60 * 60 * 24  # 24 часа
AUTOTRADE_RATE_LIMIT_INTERVAL = 1.1
AUTOTRADE_RETRY_DELAY = 2.0
AUTOTRADE_REQUEST_ATTEMPTS = 3


class AutoTradeAPIError(Exception):
    pass


class AutoTradeHTTPError(AutoTradeAPIError):
    pass


class AutoTradeClient:
    def __init__(self, auth_key: str):
        self.auth_key: str = auth_key
        self.endpoint: str = 'https://api2.autotrade.su/?json'
        self._rate_limit_scope = f'api:{sha256(auth_key.encode()).hexdigest()[:16]}'
        self._client = self._build_client()

    def _build_client(self) -> Client | SupplierCacheClient:
        common_kwargs = {
            'timeout': Timeout(timeout=30),
            'headers': {
                'Accept': 'application/json',
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'User-Agent': 'DVIG API AutoTrade Client/1.0',
            },
            'follow_redirects': True,
        }

        if not settings.DEBUG:
            return Client(**common_kwargs)

        cache_path = Path(settings.BASE_DIR) / '.cache' / 'hishel' / 'autotrade-v2.sqlite3'
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info('Hishel cache enabled: %s, ttl=%s seconds', cache_path, HISHEL_CACHE_TTL)

        return SupplierCacheClient(
            **common_kwargs,
            storage=SqliteStorage(
                database_path=str(cache_path),
                default_ttl=HISHEL_CACHE_TTL,
            ),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def __getattr__(self, method_name: str):
        """
        Позволяет вызывать API-методы так:

            client.getStoragesList()
            client.getSomething(foo="bar")
            client.getSomething({"foo": "bar"})

        Любой неизвестный атрибут становится API-методом AutoTrade
        """

        if method_name.startswith('_'):
            raise AttributeError(method_name)

        def api_method(*args: Any, **kwargs: Any) -> Any:
            params = self._build_params(args=args, kwargs=kwargs)
            return self.call(method_name, **params)

        api_method.__name__ = method_name
        api_method.__qualname__ = f'{self.__class__.__name__}.{method_name}'

        return api_method

    @staticmethod
    def _build_params(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        Для универсального клиента позиционные аргументы почти бесполезны,
        потому что API ждёт именованные параметры

        Поддерживаем только один позиционный dict:

            client.someMethod({"foo": "bar"})

        Или kwargs:

            client.someMethod(foo="bar")
        """

        if not args:
            return kwargs

        if len(args) == 1 and isinstance(args[0], Mapping):
            return {
                **dict(args[0]),
                **kwargs,
            }

        raise TypeError('AutoTrade API methods support only keyword arguments or one positional dict argument')

    def call(self, method: str, **params: Any) -> Any:
        """Вызов API методов"""

        payload: dict[str, Any] = {
            'auth_key': self.auth_key,
            'method': method,
        }

        if params:
            payload['params'] = params

        for attempt in range(1, AUTOTRADE_REQUEST_ATTEMPTS + 1):
            response = self._request(payload)
            data = self._parse_response(response)

            try:
                self._raise_for_api_error(data)
            except AutoTradeAPIError:
                rate_limited = isinstance(data, dict) and data.get('code') in (7, '7')
                if not rate_limited or attempt == AUTOTRADE_REQUEST_ATTEMPTS:
                    raise

                logger.warning(
                    'AutoTrade API rate limit exceeded, retrying in %s seconds (%s/%s)',
                    AUTOTRADE_RETRY_DELAY,
                    attempt,
                    AUTOTRADE_REQUEST_ATTEMPTS,
                )
                time.sleep(AUTOTRADE_RETRY_DELAY)
            else:
                return data

        raise RuntimeError('AutoTrade API retry loop exhausted')

    def _request(self, payload: dict[str, Any]) -> HTTPXResponse:
        for attempt in range(1, AUTOTRADE_REQUEST_ATTEMPTS + 1):
            with supplier_rate_limit(
                'autotrade',
                min_interval=AUTOTRADE_RATE_LIMIT_INTERVAL,
                scope=self._rate_limit_scope,
            ):
                try:
                    response = self._client.post(
                        self.endpoint,
                        data={'data': dumps(payload, ensure_ascii=False)},
                        extensions={'caching': {'ttl': HISHEL_CACHE_TTL}},
                    )
                except HTTPError as exc:
                    raise AutoTradeHTTPError(f'AutoTrade connection error: {exc}') from exc

            if settings.DEBUG:
                logger.debug(
                    'HTTP cache: from_cache=%s status=%s method=%s',
                    response.extensions.get('caching', {}).get('from_cache'),
                    response.status_code,
                    payload.get('method'),
                )

            if response.status_code not in [429, 500] or attempt == AUTOTRADE_REQUEST_ATTEMPTS:
                break

            logger.warning(
                'AutoTrade returned HTTP %s, retrying in %s seconds (%s/%s)',
                response.status_code,
                AUTOTRADE_RETRY_DELAY,
                attempt,
                AUTOTRADE_REQUEST_ATTEMPTS,
            )
            time.sleep(AUTOTRADE_RETRY_DELAY)

        if response.status_code >= 400:
            raise AutoTradeHTTPError(f'AutoTrade returned HTTP {response.status_code}: {response.text[:500]}')

        return response

    @staticmethod
    def _parse_response(response: HTTPXResponse) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise AutoTradeAPIError(f'AutoTrade returned non-JSON response: {response.text[:500]}') from exc

    @staticmethod
    def _raise_for_api_error(data: Any) -> None:
        if not isinstance(data, dict):
            return

        error = data.get('error') or data.get('errors')

        if error:
            raise AutoTradeAPIError(f'AutoTrade API error: {error}')

        code = data.get('code')
        if code not in (None, '', 0, '0'):
            message = data.get('message')
            detail = f'{code}: {message}' if message else str(code)
            raise AutoTradeAPIError(f'AutoTrade API error {detail}')

        status = data.get('status')

        if isinstance(status, str) and status.lower() in {'error', 'fail', 'failed'}:
            raise AutoTradeAPIError(f'AutoTrade API error response: {data}')
