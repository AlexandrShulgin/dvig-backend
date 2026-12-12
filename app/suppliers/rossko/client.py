from typing import Any, Self

import logging

from hashlib import sha256
from pathlib import Path
from functools import wraps
from xml.etree.ElementTree import Element, tostring, SubElement

from django.conf import settings

from httpx import (
    Client,
    Cookies,
    Timeout,
    Response as HTTPXResponse,
    HTTPError,
)
from hishel import SqliteStorage
from constance import config

from common.locks import redis_lock
from suppliers.common.cache import SupplierCacheClient
from suppliers.common.client import BaseClient
from suppliers.rossko.session import RosskoBrowserSession, get_rossko_browser_session


logger = logging.getLogger(__name__)


HISHEL_CACHE_TTL = 60 * 60 * 24  # 24 часа
ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN = 'https://ekb.rossko.ru'
ROSSKO_DEFAULT_DELIVERY_TYPE = '000000001'
ROSSKO_DEFAULT_CURRENCY_CODE = '643'
ROSSKO_DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'
)
ANTI_BOT_STATUSES = frozenset({401, 403, 429, 503})


class RosskoAPIError(Exception):
    """Ошибка API Rossko"""


class RosskoHTTPError(RosskoAPIError):
    """HTTP-ошибка при обращении к Rossko"""


def bool_param(value: bool) -> str:
    return 'true' if value else 'false'


class RosskoClient(BaseClient):
    """Клиент web API Rossko через общий proxy проекта"""

    def __init__(
        self,
        *,
        authorization_domain: str | None = None,
        proxy: str | None = None,
        use_proxy: bool | None = None,
        initialize_session: bool = True,
    ) -> None:
        self.authorization_domain = (authorization_domain or ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN).rstrip('/')
        self.authorization_session: str | None = None
        self._cookies = Cookies()
        self._user_agent = ROSSKO_DEFAULT_USER_AGENT
        self._language = 'ru-RU'
        if initialize_session:
            self._apply_browser_session(get_rossko_browser_session(f'{self.authorization_domain}/'))
        use_proxy = config.ROSSKO_USE_PROXY if use_proxy is None else use_proxy
        self.proxy = proxy if proxy is not None else self.get_proxy() if use_proxy else None
        self.search_base_url = 'https://searchform.rossko.ru/api'
        self.product_base_url = 'https://productcard.rossko.ru/api'
        self._client = self._build_client()

    def _build_headers(self) -> dict[str, str]:
        headers: dict = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': f'{self._language},ru;q=0.9,en;q=0.8',
            'Cache-Control': 'no-cache',
            'Origin': self.authorization_domain or ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN,
            'Pragma': 'no-cache',
            'Referer': f'{self.authorization_domain or ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN}/',
            'Source': 'frontend',
            'User-Agent': self._user_agent,
        }

        headers['Authorization-Domain'] = self.authorization_domain
        if self.authorization_session:
            headers['Authorization-Session'] = self.authorization_session

        return headers

    def _build_client(self) -> Client | SupplierCacheClient:
        common_kwargs: dict = {
            'timeout': Timeout(timeout=30),
            'headers': self._build_headers(),
            'cookies': self._cookies,
            'proxy': self.proxy,
            'follow_redirects': True,
        }

        if not settings.DEBUG:
            return Client(**common_kwargs)

        cache_path = Path(settings.BASE_DIR) / '.cache' / 'hishel' / 'rossko-v2.sqlite3'
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info('Hishel cache enabled: %s, ttl=%s seconds', cache_path, HISHEL_CACHE_TTL)

        return SupplierCacheClient(
            **common_kwargs,
            storage=SqliteStorage(
                database_path=str(cache_path),
                default_ttl=HISHEL_CACHE_TTL,
            ),
        )

    @staticmethod
    def _get_header_session(response: HTTPXResponse) -> str | None:
        return (
            response.headers.get('Authorization-Session')
            or response.headers.get('authorization-session')
            or response.headers.get('X-Authorization-Session')
            or response.headers.get('x-authorization-session')
        )

    @staticmethod
    def _get_cookie_session(response: HTTPXResponse) -> str | None:
        return response.cookies.get('auth')

    @classmethod
    def _get_response_session(cls, response: HTTPXResponse) -> str | None:
        return cls._get_header_session(response) or cls._get_cookie_session(response)

    def _set_authorization_session(self, session: str) -> None:
        self.authorization_session = session
        self._client.headers['Authorization-Session'] = session

    def _apply_browser_session(self, session: RosskoBrowserSession) -> None:
        self.authorization_session = session.authorization_session
        self._cookies = session.httpx_cookies()
        self._user_agent = session.user_agent
        self._language = session.language

    def initialize_session(self, *, force_refresh: bool = False) -> str | None:
        """Обновляет cookies и User-Agent через Camoufox"""

        self._apply_browser_session(
            get_rossko_browser_session(f'{self.authorization_domain}/', force_refresh=force_refresh)
        )
        self._client.headers.pop('Authorization-Session', None)
        self._client.headers.update(self._build_headers())
        self._client.cookies.clear()
        self._client.cookies.update(self._cookies)
        return self.authorization_session

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def request_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        response = self._send_json_request(url, params)

        if response.status_code in ANTI_BOT_STATUSES:
            self.initialize_session(force_refresh=True)
            response = self._send_json_request(url, params)

        if response.status_code >= 400:
            raise RosskoHTTPError(f'Rossko returned HTTP {response.status_code}: {response.text[:500]}')

        return self._parse_response(response)

    def _send_json_request(self, url: str, params: dict[str, Any] | None = None) -> HTTPXResponse:
        try:
            response = self._client.get(
                url,
                params=params,
                extensions={'caching': {'ttl': HISHEL_CACHE_TTL}},
            )
        except HTTPError as exc:
            raise RosskoHTTPError(f'Rossko connection error: {exc}') from exc

        if settings.DEBUG:
            logger.debug(
                'Rossko HTTP cache: from_cache=%s status=%s url=%s',
                response.extensions.get('caching', {}).get('from_cache'),
                response.status_code,
                response.url,
            )

        if not self.authorization_session and (session := self._get_response_session(response)):
            self._set_authorization_session(session)

        return response

    @staticmethod
    def _parse_response(response: HTTPXResponse) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise RosskoAPIError(f'Rossko returned non-JSON response: {response.text[:500]}') from exc

    def autocomplete(self, search_string: str) -> list[dict[str, Any]]:
        url = f'{self.search_base_url}/Search/Autocomplete'
        result = self.request_json(url, params={'searchString': search_string})
        if not isinstance(result, list):
            raise RosskoAPIError(f'Rossko autocomplete returned unexpected payload: {result!r}')

        return result

    def delivery_schema(self, *, new_cart: bool = True) -> dict[str, Any]:
        url = f'{self.product_base_url}/Delivery/GetDeliverySchema'
        result = self.request_json(url, params={'newCart': bool_param(new_cart)})
        if not isinstance(result, dict):
            raise RosskoAPIError(f'Rossko delivery schema returned unexpected payload: {result!r}')

        return result

    def find_goods(self, *, brand: str, article: str) -> list[dict[str, Any]]:
        return self.autocomplete(f'{brand} · {article}')

    def product_card(
        self,
        goods_code: str,
        *,
        currency_code: str = ROSSKO_DEFAULT_CURRENCY_CODE,
        uin: str = '',
        tariff_timings: bool = True,
        new_cart: bool = True,
        address_guid: str = '',
        delivery_type: str = ROSSKO_DEFAULT_DELIVERY_TYPE,
    ) -> dict[str, Any]:
        url = f'{self.product_base_url}/Product/Card/{goods_code}'
        result = self.request_json(
            url,
            params={
                'CurrencyCode': currency_code,
                'uin': uin,
                'tariffTimings': bool_param(tariff_timings),
                'newCart': bool_param(new_cart),
                'addressGuid': address_guid,
                'deliveryType': delivery_type,
            },
        )
        if not isinstance(result, dict):
            raise RosskoAPIError(f'Rossko product card returned unexpected payload: {result!r}')

        return result

    def product_crosses(
        self,
        goods_code: str,
        *,
        currency_code: str = ROSSKO_DEFAULT_CURRENCY_CODE,
        uin: str = '',
        extended_crosses: bool = False,
        include_repair_kits: bool = False,
        tariff_timings: bool = True,
        filter_by_selected_stock: str = '',
        new_cart: bool = True,
        address_guid: str = '',
        delivery_type: str = ROSSKO_DEFAULT_DELIVERY_TYPE,
        search_by_category: bool = True,
    ) -> dict[str, Any]:
        url = f'{self.product_base_url}/Product/Crosses/{goods_code}'
        result = self.request_json(
            url,
            params={
                'CurrencyCode': currency_code,
                'uin': uin,
                'extendedCrosses': bool_param(extended_crosses),
                'includeRepairKits': bool_param(include_repair_kits),
                'tariffTimings': bool_param(tariff_timings),
                'filterBySelectedStock': filter_by_selected_stock,
                'newCart': bool_param(new_cart),
                'addressGuid': address_guid,
                'deliveryType': delivery_type,
                'searchByCategory': bool_param(search_by_category),
            },
        )
        if not isinstance(result, dict):
            raise RosskoAPIError(f'Rossko crosses returned unexpected payload: {result!r}')

        return result

    def car_types(self, goods_code: str) -> list[dict[str, Any]]:
        """Применимость товара к авто: GET /Product/CarTypes/{goods_code}.

        Формат: [{name: <марка>, carModels: [{name: <модель>, beginDate, engines: [str]}]}].
        """
        url = f'{self.product_base_url}/Product/CarTypes/{goods_code}'
        result = self.request_json(url)
        if not isinstance(result, list):
            raise RosskoAPIError(f'Rossko car types returned unexpected payload: {result!r}')

        return result


# ═══════════════════════════════════════════════════════════════════════
# Rossko API v2.1 — системный XML-API (не сайтовый)
# ═══════════════════════════════════════════════════════════════════════

ROSSKO_API_BASE_URL = 'https://api.rossko.ru/service/v2.1'
ROSSKO_API_USER_AGENT = 'DVIG Rossko API Client/2.1'
ROSSKO_API_NAMESPACE = 'https://api.rossko.ru/'
SOAP_NAMESPACE = 'http://schemas.xmlsoap.org/soap/envelope/'


class RosskoSystemAPIError(Exception):
    """Ошибка системного API Rossko v2.1"""


class RosskoSystemHTTPError(RosskoSystemAPIError):
    """HTTP-ошибка при обращении к системному API Rossko"""


class RosskoSystemXMLError(RosskoSystemAPIError):
    """Ошибка разбора XML-ответа Rossko"""


def system_rate_limit(func):
    """Ограничивает запросы к системному API Rossko: 300/мин, 100000/сутки"""

    @wraps(func)
    def wrapper(self: RosskoAPIClient, *args: Any, **kwargs: Any) -> Any:
        with redis_lock(self._rate_limit_key, timeout=30, blocking=True, blocking_timeout=60):
            return func(self, *args, **kwargs)

    return wrapper


class RosskoAPIClient:
    """Клиент системного API Rossko v2.1

    Использует KEY1/KEY2 из constance для авторизации.
    API возвращает XML; клиент парсит его в словари/списки Python.

    Лимиты: 300 запросов/мин, 100000/сутки.
    """

    def __init__(
        self,
        *,
        key1: str | None = None,
        key2: str | None = None,
    ) -> None:
        self.key1 = key1
        self.key2 = key2
        self.base_url = ROSSKO_API_BASE_URL
        self._rate_limit_key = self._build_rate_limit_key()
        self._client = self._build_client()

    @classmethod
    def from_constance(cls) -> Self:
        """Создаёт клиент из настроек constance"""
        key1 = config.ROSSKO_FIRST_KEY or None
        key2 = config.ROSSKO_SECOND_KEY or None
        if not key1 or not key2:
            raise RosskoSystemAPIError('Не заданы ключи Rossko API в constance: ROSSKO_FIRST_KEY и ROSSKO_SECOND_KEY')
        return cls(key1=key1, key2=key2)

    def _build_rate_limit_key(self) -> str:
        payload = f'rossko_system:{self.key1 or ""}'
        return f'rossko_api_system:{sha256(payload.encode()).hexdigest()[:16]}'

    def _build_headers(self) -> dict[str, str]:
        return {
            'Accept': 'application/xml, text/xml, */*',
            'User-Agent': ROSSKO_API_USER_AGENT,
        }

    def _build_client(self) -> Client | SupplierCacheClient:
        common_kwargs = {
            'timeout': Timeout(timeout=30),
            'headers': self._build_headers(),
            'follow_redirects': True,
        }

        if not settings.DEBUG:
            return Client(**common_kwargs)

        cache_path = Path(settings.BASE_DIR) / '.cache' / 'hishel' / 'rossko_api-v2.sqlite3'
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info('Rossko API cache enabled: %s, ttl=%s seconds', cache_path, HISHEL_CACHE_TTL)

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

    # ── XML helpers ─────────────────────────────────────────────

    @staticmethod
    def _parse_xml(text: str) -> dict[str, Any]:
        """Парсит XML-строку в словарь Python

        Использует defusedxml для защиты от XML-атак (entity expansion, billion laughs)
        на ответах внешнего API.
        """
        from xml.etree.ElementTree import ParseError

        from defusedxml.ElementTree import fromstring

        try:
            root = fromstring(text.strip())
        except (ParseError, ValueError) as exc:
            # defusedxml поднимает подклассы ValueError (EntitiesForbidden и т.п.)
            raise RosskoSystemXMLError(f'Rossko API returned invalid XML: {exc}') from exc

        return RosskoAPIClient._element_to_dict(root)

    @staticmethod
    def _element_to_dict(element) -> Any:
        """Рекурсивно преобразует XML Element в dict/list/str"""
        from xml.etree.ElementTree import Element

        if not isinstance(element, Element):
            return element

        # Если у элемента есть атрибуты — сохраняем их под ключом '@attrs'
        result: dict[str, Any] = {}
        if element.attrib:
            result['@attrs'] = dict(element.attrib)

        # Дочерние элементы
        children: list[Element] = list(element)
        if not children:
            text = (element.text or '').strip()
            if result:
                if text:
                    result['#text'] = text
                return result
            return text or (result or None)

        # Группируем дочерние элементы по тегу
        child_groups: dict[str, list] = {}
        for child in children:
            tag = child.tag.rsplit('}', 1)[-1]
            parsed = RosskoAPIClient._element_to_dict(child)
            if tag not in child_groups:
                child_groups[tag] = []
            child_groups[tag].append(parsed)

        for tag, values in child_groups.items():
            # Если тег встречается один раз — разворачиваем список
            result[tag] = values[0] if len(values) == 1 else values

        text = (element.text or '').strip()
        if text and result:
            result['#text'] = text
        elif text and not result:
            return text

        return result

    @staticmethod
    def _api_error_from_xml(data: dict[str, Any]) -> str | None:
        """Извлекает сообщение об ошибке из XML-ответа Rossko"""
        if isinstance(data, dict):
            error = data.get('error') or data.get('Error')
            if error:
                if isinstance(error, dict):
                    msg = error.get('#text') or error.get('message') or str(error)
                else:
                    msg = str(error)
                return msg
            status = data.get('status') or data.get('Status')
            if isinstance(status, str) and status.lower() in ('error', 'fail', 'failed'):
                return data.get('message') or data.get('Message') or status
        return None

    # ── HTTP ───────────────────────────────────────────────────

    @system_rate_limit
    def _request(self, service: str, **params: Any) -> dict[str, Any]:
        """Вызывает SOAP-операцию Rossko API v2.1"""
        url = f'{self.base_url}/{service}'
        request_params: dict[str, Any] = {
            'KEY1': self.key1,
            'KEY2': self.key2,
            **params,
        }
        envelope = Element(f'{{{SOAP_NAMESPACE}}}Envelope')
        operation = SubElement(
            SubElement(envelope, f'{{{SOAP_NAMESPACE}}}Body'), f'{{{ROSSKO_API_NAMESPACE}}}{service}'
        )
        for name, value in request_params.items():
            if value is not None:
                SubElement(operation, f'{{{ROSSKO_API_NAMESPACE}}}{name}').text = str(value)

        try:
            response = self._client.post(
                url,
                content=tostring(envelope, encoding='utf-8', xml_declaration=True),
                headers={
                    'Content-Type': 'text/xml; charset=utf-8',
                    'SOAPAction': f'"{ROSSKO_API_NAMESPACE}{service}"',
                },
                extensions={'caching': {'ttl': HISHEL_CACHE_TTL}},
            )
        except HTTPError as exc:
            raise RosskoSystemHTTPError(f'Rossko API connection error: {exc}') from exc

        if settings.DEBUG:
            logger.debug(
                'Rossko API cache: from_cache=%s status=%s service=%s',
                response.extensions.get('caching', {}).get('from_cache'),
                response.status_code,
                service,
            )

        if response.status_code >= 400:
            raise RosskoSystemHTTPError(f'Rossko API returned HTTP {response.status_code}: {response.text[:500]}')

        return self._parse_xml_response(response)

    def _parse_xml_response(self, response: HTTPXResponse) -> dict[str, Any]:
        text = response.text.strip()
        if not text:
            raise RosskoSystemAPIError('Rossko API returned empty response')

        data = self._parse_xml(text)
        if data is None:
            raise RosskoSystemAPIError(f'Rossko API returned unparsable XML: {text[:500]}')

        if error_msg := self._api_error_from_xml(data):
            raise RosskoSystemAPIError(f'Rossko API error: {error_msg}')

        return data if isinstance(data, dict) else {'result': data}

    # ── GetSearch — поиск запчастей ──────────────────────────────

    def get_search(
        self,
        *,
        part: str,
        brand: str | None = None,
        address_id: str | None = None,
        delivery_type: str | None = None,
    ) -> dict[str, Any]:
        """Поиск запчастей по артикулу и бренду

        SOAP /service/v2.1/GetSearch

        Обязательные поля (с версии 03.06.2020): address_id, delivery_type.
        Без них API может не вернуть информацию о доставке.
        """
        params: dict[str, Any] = {
            'text': f'{brand} {part}' if brand else part,
            'delivery_id': delivery_type or ROSSKO_DEFAULT_DELIVERY_TYPE,
        }
        if address_id:
            params['address_id'] = address_id
        return self._request('GetSearch', **params)

    # ── GetCheckoutDetails — реквизиты оформления заказа ─────────

    def get_checkout_details(self) -> dict[str, Any]:
        """Получает реквизиты оформления: адреса доставки, коды доставок, склады

        GET /service/v2.1/GetCheckoutDetails
        """
        return self._request('GetCheckoutDetails')

    # ── GetDeliveryDetails — волны доставок ──────────────────────

    def get_delivery_details(
        self,
        *,
        address_id: str,
        delivery_type: str,
    ) -> dict[str, Any]:
        """Получает доступные волны (слоты) доставки

        GET /service/v2.1/GetDeliveryDetails
        """
        return self._request(
            'GetDeliveryDetails',
            address_id=address_id,
            delivery_type=delivery_type,
        )

    # ── GetCheckout — оформление заказа ──────────────────────────

    def get_checkout(
        self,
        *,
        address_id: str,
        delivery_type: str,
        delivery_id: str | None = None,
        items: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Оформляет заказ в Rossko

        GET /service/v2.1/GetCheckout

        items — список словарей с ключами part, brand, quantity, price и др.
        Дополнительные параметры: fio, phone, email, comment и т.д.
        """
        params: dict[str, Any] = {
            'address_id': address_id,
            'delivery_type': delivery_type,
            **kwargs,
        }
        if delivery_id:
            params['delivery_id'] = delivery_id
        if items:
            for i, item in enumerate(items):
                for key, value in item.items():
                    params[f'{key}[{i}]'] = value
        return self._request('GetCheckout', **params)

    # ── GetOrders — получение заказов ────────────────────────────

    def get_orders(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        order_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Получает список заказов с фильтрацией

        GET /service/v2.1/GetOrders

        date_from/date_to в формате YYYY-MM-DD.
        """
        params: dict[str, Any] = {}
        if date_from:
            params['date_from'] = date_from
        if date_to:
            params['date_to'] = date_to
        if order_id:
            params['order_id'] = order_id
        if status:
            params['status'] = status
        return self._request('GetOrders', **params)

    # ── GetBrokenWave — заблокированные волны доставки ───────────

    def get_broken_wave(
        self,
        *,
        action: str = 'list',
        wave_id: str | None = None,
    ) -> dict[str, Any]:
        """Просмотр/удаление заблокированных волн доставки

        GET /service/v2.1/GetBrokenWave

        action: 'list' (список) или 'delete' (удалить конкретную волну).
        wave_id обязателен при action='delete'.
        """
        params: dict[str, Any] = {'action': action}
        if wave_id:
            params['wave_id'] = wave_id
        return self._request('GetBrokenWave', **params)

    # ── GetSettlements — взаиморасчёты ───────────────────────────

    def get_settlements(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Получает информацию по взаиморасчётам и реализациям

        GET /service/v2.1/GetSettlements

        date_from/date_to в формате YYYY-MM-DD.
        """
        params: dict[str, Any] = {}
        if date_from:
            params['date_from'] = date_from
        if date_to:
            params['date_to'] = date_to
        return self._request('GetSettlements', **params)
