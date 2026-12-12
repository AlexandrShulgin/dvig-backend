from typing import Any, Self

from logging import getLogger

from time import sleep, monotonic

from httpx import (
    Client,
    Response as HTTPXResponse,
    HTTPError,
)
from constance import config

from suppliers.common.client import supplier_rate_limit


SHATEM_API_BASE_URL = 'https://api.shate-m.ru'
SHATEM_DEFAULT_USER_AGENT = 'DVIG API Shate-M Client/1.0'
SHATEM_TOKEN_EXPIRY_SKEW = 30
SHATEM_REQUEST_INTERVAL = 0.45
SHATEM_REQUEST_ATTEMPTS = 3
SHATEM_RETRY_DELAY = 2
SHATEM_READ_PATHS = {
    '/api/v1/articles/search',
    '/api/v1/prices/search',
    '/api/v1/prices/search/with_article_info',
}
logger = getLogger(__name__)


class ShateMAPIError(Exception):
    """Ошибка API Шате-М"""


class ShateMHTTPError(ShateMAPIError):
    """HTTP-ошибка при обращении к Шате-М"""


class ShateMAuthError(ShateMAPIError):
    """Ошибка авторизации в Шате-М"""


class ShateMClient:
    """Клиент web API Шате-М

    Авторизация через Bearer-токен, полученный по API-ключу.
    Токен обновляется перед истечением и после ответа 401/403.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        client: Client | None = None,
    ) -> None:
        self.api_key = api_key
        self.access_token = access_token
        self.base_url = SHATEM_API_BASE_URL
        self._token_expires_at: float | None = None
        self._client = client or Client(
            timeout=30,
            headers={
                'Accept': 'application/json',
                'User-Agent': SHATEM_DEFAULT_USER_AGENT,
            },
            follow_redirects=True,
        )

        if not self.access_token:
            self.authenticate()
        else:
            self._set_access_token(self.access_token)

    @classmethod
    def from_constance(cls) -> Self:
        """Создаёт клиент из настроек constance"""
        api_key = config.SHATEM_API_KEY or None
        if not api_key:
            raise ShateMAuthError('Не задан SHATEM_API_KEY в constance')
        return cls(api_key=api_key)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    # ── Auth ──────────────────────────────────────────────────────────

    def authenticate(self) -> str:
        """Получает Bearer-токен и сохраняет его в клиенте"""
        if not self.api_key:
            raise ShateMAuthError('Нет API-ключа для авторизации в Шате-М')

        response = self._send('POST', '/api/v1/auth/loginByapiKey', data={'apikey': self.api_key})
        if response.status_code >= 400:
            raise ShateMAuthError(f'Shate-M authentication failed (HTTP {response.status_code})')

        payload = self._parse_response(response)
        try:
            token = payload['access_token']
            expires_in = int(payload['expires_in'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ShateMAuthError('Shate-M returned invalid auth payload') from exc

        self._set_access_token(token)
        self._token_expires_at = monotonic() + max(0, expires_in - SHATEM_TOKEN_EXPIRY_SKEW)
        return token

    def _set_access_token(self, token: str) -> None:
        self.access_token = token
        self._client.headers['Authorization'] = f'Bearer {token}'

    # ── HTTP helpers ──────────────────────────────────────────────────

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Выполняет HTTP-запрос к API Шате-М"""
        if self._token_expires_at is not None and monotonic() >= self._token_expires_at:
            self.authenticate()

        response = self._send(method, path, params=params, data=data, json=json)
        if response.status_code in {401, 403}:
            self.authenticate()
            response = self._send(method, path, params=params, data=data, json=json)

        if response.status_code in {401, 403}:
            raise ShateMAuthError(f'Shate-M authentication failed (HTTP {response.status_code})')

        if response.status_code == 429:
            raise ShateMHTTPError('Shate-M rate limit exceeded (HTTP 429)')

        if response.status_code >= 400:
            raise ShateMHTTPError(f'Shate-M returned HTTP {response.status_code}: {response.text[:500]}')

        return self._parse_response(response)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json: Any = None,
    ) -> HTTPXResponse:
        """Повторяет временно неудачные запросы чтения без повтора операций изменения данных"""
        attempts = SHATEM_REQUEST_ATTEMPTS if method == 'GET' or (method == 'POST' and path in SHATEM_READ_PATHS) else 1
        for attempt in range(1, attempts + 1):
            try:
                with supplier_rate_limit('shatem', min_interval=SHATEM_REQUEST_INTERVAL):
                    response = self._client.request(
                        method=method,
                        url=f'{self.base_url}{path}',
                        params=params,
                        data=data,
                        json=json,
                    )
            except HTTPError as exc:
                if attempt == attempts:
                    raise ShateMHTTPError(
                        f'Shate-M connection error: {method} {path} ({attempt} attempts): {exc}'
                    ) from exc
                reason = type(exc).__name__
            else:
                if response.status_code not in {429, 500, 502, 503, 504} or attempt == attempts:
                    return response
                reason = f'HTTP {response.status_code}'
                response.close()
            delay = SHATEM_RETRY_DELAY * attempt
            logger.warning('Shate-M %s %s: %s; retry %s/%s in %ss', method, path, reason, attempt, attempts, delay)
            sleep(delay)
        raise RuntimeError('Shate-M retry loop exhausted')

    @staticmethod
    def _parse_response(response: HTTPXResponse) -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise ShateMAPIError(f'Shate-M returned non-JSON response: {response.text[:500]}') from exc

    # ── Locations (склады) ────────────────────────────────────────────

    def get_locations(self) -> list[dict[str, Any]]:
        """GET /api/v1/locations — список складов"""
        result = self._request('GET', '/api/v1/locations')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M locations returned unexpected payload: {result!r}')
        return result

    # ── Trademarks (торговые марки) ───────────────────────────────────

    def get_trademarks(self) -> list[dict[str, Any]]:
        """GET /api/v1/trademarks — список торговых марок"""
        result = self._request('GET', '/api/v1/trademarks')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M trademarks returned unexpected payload: {result!r}')
        return result

    def get_trademark(self, trade_mark_name: str) -> dict[str, Any]:
        """GET /api/v1/trademarks/{tradeMarkName} — информация о торговой марке"""
        result = self._request('GET', f'/api/v1/trademarks/{trade_mark_name}')
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M trademark returned unexpected payload: {result!r}')
        return result

    # ── Articles (артикулы) ───────────────────────────────────────────

    def get_article(self, article_id: int, *, include: str | None = None) -> dict[str, Any]:
        """GET /api/v1/articles/{articleId} — информация об артикуле"""
        params = {}
        if include:
            params['include'] = include
        result = self._request('GET', f'/api/v1/articles/{article_id}', params=params)
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M article returned unexpected payload: {result!r}')
        return result

    def get_article_analogs(self, article_id: int, *, include: str | None = None) -> dict[str, Any]:
        """GET /api/v1/articles/{articleId}/analogs — аналоги артикула"""
        params = {}
        if include:
            params['include'] = include
        result = self._request('GET', f'/api/v1/articles/{article_id}/analogs', params=params)
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M analogs returned unexpected payload: {result!r}')
        return result

    def search_articles(
        self,
        search_string: str,
        *,
        include: str | None = None,
        trade_mark_names: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """GET /api/v1/articles/search — поиск артикулов по строке"""
        params: dict[str, Any] = {'searchString': search_string}
        if include:
            params['include'] = include
        if trade_mark_names:
            params['tradeMarkNames'] = trade_mark_names
        result = self._request('GET', '/api/v1/articles/search', params=params)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M article search returned unexpected payload: {result!r}')
        return result

    def search_articles_batch(
        self,
        *,
        keys: list[dict[str, str]] | None = None,
        ids: list[int] | None = None,
        include: str | None = None,
    ) -> list[dict[str, Any]]:
        """POST /api/v1/articles/search — поиск артикулов по фильтру"""
        body: dict[str, Any] = {}
        if keys:
            body['keys'] = keys
        if ids:
            body['ids'] = [{'id': i} for i in ids]
        params = {'include': include} if include else None
        result = self._request('POST', '/api/v1/articles/search', params=params, json=body)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M batch search returned unexpected payload: {result!r}')
        return result

    # ── Prices (проценка) ─────────────────────────────────────────────

    def search_prices(
        self,
        article_ids: int | list[int],
        *,
        delivery_address_codes: list[str] | None = None,
        agreement_code: str | None = None,
        delivery_date_time: str | None = None,
        is_pickup: bool | None = None,
        include_analogs: bool = False,
    ) -> list[dict[str, Any]]:
        """POST /api/v1/prices/search — поиск ценовых предложений"""
        ids = [article_ids] if isinstance(article_ids, int) else article_ids
        body = [{'articleId': article_id, 'includeAnalogs': include_analogs} for article_id in ids]
        params: dict[str, Any] = {}
        if delivery_address_codes:
            params['deliveryAddressCode'] = delivery_address_codes
        if agreement_code:
            params['agreementCode'] = agreement_code
        if delivery_date_time:
            params['deliveryDateTime'] = delivery_date_time
        if is_pickup is not None:
            params['isPickup'] = is_pickup
        result = self._request('POST', '/api/v1/prices/search', params=params, json=body)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M prices returned unexpected payload: {result!r}')
        return result

    def search_prices_with_article_info(
        self,
        article_ids: int | list[int],
        *,
        delivery_address_codes: list[str] | None = None,
        agreement_code: str | None = None,
        delivery_date_time: str | None = None,
        is_pickup: bool | None = None,
        include_analogs: bool = False,
    ) -> list[dict[str, Any]]:
        """POST /api/v1/prices/search/with_article_info — проценка с информацией об артикуле"""
        ids = [article_ids] if isinstance(article_ids, int) else article_ids
        body = [{'articleId': article_id, 'includeAnalogs': include_analogs} for article_id in ids]
        params: dict[str, Any] = {}
        if delivery_address_codes:
            params['deliveryAddressCode'] = delivery_address_codes
        if agreement_code:
            params['agreementCode'] = agreement_code
        if delivery_date_time:
            params['deliveryDateTime'] = delivery_date_time
        if is_pickup is not None:
            params['isPickup'] = is_pickup
        result = self._request(
            'POST',
            '/api/v1/prices/search/with_article_info',
            params=params,
            json=body,
        )
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M prices with article returned unexpected payload: {result!r}')
        return result

    # ── Customer (клиент) ─────────────────────────────────────────────

    def get_customer_agreements(self) -> list[dict[str, Any]]:
        """GET /api/v1/customer/agreements — договоры клиента"""
        result = self._request('GET', '/api/v1/customer/agreements')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M agreements returned unexpected payload: {result!r}')
        return result

    def get_customer_info(self) -> list[dict[str, Any]]:
        """GET /api/v1/customer/info — информация о клиенте"""
        result = self._request('GET', '/api/v1/customer/info')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M customer info returned unexpected payload: {result!r}')
        return result

    # ── Delivery (доставка) ───────────────────────────────────────────

    def get_delivery_addresses(self) -> list[dict[str, Any]]:
        """GET /api/v1/delivery/addresses — адреса доставок"""
        result = self._request('GET', '/api/v1/delivery/addresses')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M delivery addresses returned unexpected payload: {result!r}')
        return result

    def get_available_date_times(
        self,
        *,
        location_code: str,
        delivery_address_code: str,
        days_count: int = 7,
    ) -> list[str]:
        """GET /api/v1/delivery/availableDateTimes — доступные даты доставки"""
        params = {
            'locationCode': location_code,
            'deliveryAddressCode': delivery_address_code,
            'daysCount': days_count,
        }
        result = self._request('GET', '/api/v1/delivery/availableDateTimes', params=params)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M available date times returned unexpected payload: {result!r}')
        return result

    # ── Cart ──────────────────────────────────────────────────────────

    def get_cart_items(
        self,
        *,
        delivery_address_code: str | None = None,
        agreement_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /api/v1/cartitems — все строки корзины"""
        params: dict[str, Any] = {}
        if delivery_address_code:
            params['deliveryAddressCode'] = delivery_address_code
        if agreement_code:
            params['agreementCode'] = agreement_code
        result = self._request('GET', '/api/v1/cartitems', params=params)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M cart items returned unexpected payload: {result!r}')
        return result

    def get_cart_item(
        self,
        cart_item_id: int,
        *,
        delivery_address_code: str | None = None,
        agreement_code: str | None = None,
    ) -> dict[str, Any]:
        """GET /api/v1/cartitems/{cartItemId} — строка корзины"""
        params: dict[str, Any] = {}
        if delivery_address_code:
            params['deliveryAddressCode'] = delivery_address_code
        if agreement_code:
            params['agreementCode'] = agreement_code
        result = self._request('GET', f'/api/v1/cartitems/{cart_item_id}', params=params)
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M cart item returned unexpected payload: {result!r}')
        return result

    def add_cart_item(
        self,
        *,
        price_id: str,
        quantity: int,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """POST /api/v1/cartitems — добавить строку в корзину"""
        body: dict[str, Any] = {
            'priceId': price_id,
            'quantity': quantity,
        }
        if comment:
            body['comment'] = comment
        result = self._request('POST', '/api/v1/cartitems', json=body)
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M add cart item returned unexpected payload: {result!r}')
        return result

    def update_cart_item(
        self,
        cart_item_id: int,
        *,
        quantity: int | None = None,
        price: float | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """PATCH /api/v1/cartitems/{cartItemId} — обновить строку корзины"""
        body: dict[str, Any] = {}
        if quantity is not None:
            body['quantity'] = quantity
        if price is not None:
            body['price'] = price
        if comment is not None:
            body['comment'] = comment
        result = self._request('PATCH', f'/api/v1/cartitems/{cart_item_id}', json=body)
        if not isinstance(result, dict):
            raise ShateMAPIError(f'Shate-M update cart item returned unexpected payload: {result!r}')
        return result

    def delete_cart_item(self, cart_item_id: int) -> None:
        """DEL /api/v1/cartitems/{cartItemId} — удалить строку корзины"""
        self._request('DELETE', f'/api/v1/cartitems/{cart_item_id}')

    def clear_cart(self) -> None:
        """DEL /api/v1/cartitems — удалить все строки корзины"""
        self._request('DELETE', '/api/v1/cartitems')

    # ── Orders (заказы) ───────────────────────────────────────────────

    def get_orders(
        self,
        *,
        page: int = 1,
        page_size: int = 25,
        start_date_time: str | None = None,
        end_date_time: str | None = None,
        ids: list[int] | None = None,
        trade_mark_name: str | None = None,
        article_code: str | None = None,
        status_code: int | None = None,
    ) -> list[dict[str, Any]]:
        """GET /api/v1/orders — список заказов с фильтрацией"""
        params: dict[str, Any] = {'page': page, 'pageSize': page_size}
        if start_date_time:
            params['startDateTime'] = start_date_time
        if end_date_time:
            params['endDateTime'] = end_date_time
        if ids:
            params['ids'] = ids
        if trade_mark_name:
            params['tradeMarkName'] = trade_mark_name
        if article_code:
            params['articleCode'] = article_code
        if status_code is not None:
            params['statusCode'] = status_code
        result = self._request('GET', '/api/v1/orders', params=params)
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M orders returned unexpected payload: {result!r}')
        return result

    # ── Order item statuses ───────────────────────────────────────────

    def get_order_item_status_codes(self) -> list[dict[str, Any]]:
        """GET /api/v1/orderItemStatusCodes — справочник статусов заказов"""
        result = self._request('GET', '/api/v1/orderItemStatusCodes')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M status codes returned unexpected payload: {result!r}')
        return result

    def get_order_item_statuses_history(self, order_item_id: int) -> list[dict[str, Any]]:
        """GET /api/v1/orderitems/{orderItemId}/statuseshistory — история статусов строки"""
        result = self._request('GET', f'/api/v1/orderitems/{order_item_id}/statuseshistory')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M status history returned unexpected payload: {result!r}')
        return result

    # ── Returns (возвраты) ────────────────────────────────────────────

    def get_returns(self) -> list[dict[str, Any]]:
        """GET /api/v1/returns — список возвратов"""
        result = self._request('GET', '/api/v1/returns')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M returns returned unexpected payload: {result!r}')
        return result

    def get_return_item_status_codes(self) -> list[dict[str, Any]]:
        """GET /api/v1/returns/returnitemstatuscodes — справочник статусов возвратов"""
        result = self._request('GET', '/api/v1/returns/returnitemstatuscodes')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M return status codes returned unexpected payload: {result!r}')
        return result

    def get_return_item_statuses_history(self, return_item_id: int) -> list[dict[str, Any]]:
        """GET /api/v1/returns/{returnItemId}/statuseshistory — история статусов возврата"""
        result = self._request('GET', f'/api/v1/returns/{return_item_id}/statuseshistory')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M return status history returned unexpected payload: {result!r}')
        return result

    def get_return_item_reasons(self) -> list[dict[str, Any]]:
        """GET /api/v1/returns/returnitemreasons — причины возврата"""
        result = self._request('GET', '/api/v1/returns/returnitemreasons')
        if not isinstance(result, list):
            raise ShateMAPIError(f'Shate-M return reasons returned unexpected payload: {result!r}')
        return result
