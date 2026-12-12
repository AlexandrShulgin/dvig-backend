from typing import Any, Self

from httpx import Client, HTTPError
from constance import config

from suppliers.common.client import supplier_rate_limit


FORUM_AUTO_API_BASE_URL = 'https://api.forum-auto.ru/v2'
FORUM_AUTO_REQUEST_INTERVAL = 1.0


class ForumAutoAPIError(Exception):
    """Ошибка API ForumAuto"""


class ForumAutoHTTPError(ForumAutoAPIError):
    """HTTP-ошибка при обращении к ForumAuto"""


class ForumAutoClient:
    """Клиент REST/JSON API ForumAuto v2"""

    def __init__(self, *, login: str, password: str, client: Client | None = None) -> None:
        if not login or not password:
            raise ForumAutoAPIError('Не заданы логин и пароль ForumAuto')

        self.login = login
        self.password = password
        self._client = client or Client(
            timeout=30,
            headers={'Accept': 'application/json', 'User-Agent': 'DVIG API ForumAuto Client/1.0'},
        )

    @classmethod
    def from_constance(cls) -> Self:
        """Создаёт клиент из настроек Constance"""

        return cls(login=config.FORUM_AUTO_LOGIN, password=config.FORUM_AUTO_PASSWORD)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def _request(self, method: str, **params: Any) -> Any:
        try:
            with supplier_rate_limit('forum_auto', min_interval=FORUM_AUTO_REQUEST_INTERVAL):
                response = self._client.get(
                    f'{FORUM_AUTO_API_BASE_URL}/{method}',
                    params={'login': self.login, 'pass': self.password, **params},
                )
        except HTTPError as exc:
            raise ForumAutoHTTPError(f'Ошибка соединения с ForumAuto: {type(exc).__name__}') from exc

        if response.status_code >= 400:
            raise ForumAutoHTTPError(f'ForumAuto вернул HTTP {response.status_code}')

        try:
            result = response.json()
        except ValueError as exc:
            raise ForumAutoAPIError('ForumAuto вернул ответ не в формате JSON') from exc

        if isinstance(result, dict):
            fault = result.get('Fault') or result.get('fault') or result
            if isinstance(fault, dict):
                code = fault.get('FaultCode', fault.get('faultcode'))
                if code is not None:
                    message = fault.get('FaultString', fault.get('faultstring', 'Неизвестная ошибка'))
                    detail = fault.get('Detail', fault.get('detail'))
                    suffix = f': {detail}' if detail else ''
                    raise ForumAutoAPIError(f'ForumAuto API error {code}: {message}{suffix}')

        return result

    def list_goods(
        self,
        article: str = '',
        *,
        cross: bool = False,
        brand: str | None = None,
        goods_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает предложения ForumAuto по артикулу или внутреннему ID"""

        if not article.strip() and not goods_id:
            raise ValueError('Укажите article или goods_id')

        params: dict[str, Any] = {'art': article, 'cross': int(cross)}
        if brand:
            params['br'] = brand
        if goods_id:
            params['gid'] = goods_id

        result = self._request('listgoods', **params)
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise ForumAutoAPIError(f'ForumAuto listGoods вернул неожиданный ответ: {result!r}')
        return result
