from typing import Any

from time import sleep

import httpx


AVITO_AUTOLOAD_BASE_URL = 'https://www.avito.ru'
AVITO_TREE_PATH = '/web/1/autoload/user-docs/tree'
AVITO_FIELDS_PATH = '/web/1/autoload/user-docs/category/{category_id}/fields'
AVITO_RETRY_STATUSES = {429, 500, 502, 503, 504}


class AvitoAutoloadDocsClient:
    """Клиент публичной документации Avito Autoload"""

    def __init__(self, *, base_url: str = AVITO_AUTOLOAD_BASE_URL, timeout: int = 30) -> None:
        self.base_url = base_url.rstrip('/')
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            headers={'Accept': 'application/json', 'User-Agent': 'DVIG Avito Autoload Sync'},
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def get_tree(self) -> list[dict[str, Any]]:
        response = self._get(AVITO_TREE_PATH)
        return response.json()['categories']

    def get_category_fields(self, category_id: int) -> dict[str, Any]:
        response = self._get(AVITO_FIELDS_PATH.format(category_id=category_id))
        return response.json()

    def _get(self, path: str, *, max_attempts: int = 5) -> httpx.Response:
        for attempt in range(1, max_attempts + 1):
            response = self._client.get(path)
            if response.status_code not in AVITO_RETRY_STATUSES:
                response.raise_for_status()
                return response

            if attempt == max_attempts:
                response.raise_for_status()

            sleep(_get_retry_delay(response, attempt))

        raise RuntimeError('Unreachable Avito retry state')


def _get_retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get('Retry-After')
    if retry_after:
        try:
            return min(float(retry_after), 60.0)
        except ValueError:
            pass

    return min(2.0 * attempt, 20.0)
