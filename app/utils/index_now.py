import logging

from re import fullmatch
from urllib.parse import urlparse

from httpx import post, HTTPError


logger = logging.getLogger(__name__)


INDEX_NOW_MAX_URLS: int = 10_000
INDEX_NOW_SUCCESS_STATUSES: set = {200, 202}


class IndexNowError(ValueError):
    """Ошибка подготовки запроса IndexNow"""


def _normalize_urls(urls: list[str]) -> list[str]:
    """Убирает пустые URL, пробелы и дубли с сохранением порядка"""

    seen: set = set()
    result: list[str] = []

    for url in urls:
        normalized_url: str = str(url).strip()

        if not normalized_url:
            continue

        _validate_url(normalized_url)

        if normalized_url in seen:
            continue

        seen.add(normalized_url)
        result.append(normalized_url)

    return result


def _validate_url(url: str) -> None:
    parsed = urlparse(url)

    if parsed.scheme not in {'http', 'https'}:
        raise IndexNowError(f'URL must use http or https scheme: {url}')

    if not parsed.netloc:
        raise IndexNowError(f'URL must be absolute: {url}')


def _get_common_host(urls: list[str]) -> str:
    """
    IndexNow POST payload требует поле host

    Все URL в одном POST-запросе должны относиться к одному host
    """

    hosts = {urlparse(url).netloc.lower() for url in urls}

    if len(hosts) != 1:
        raise IndexNowError(f'All URLs must belong to one host, got: {", ".join(sorted(hosts))}')

    return hosts.pop()


def index_now(
    key: str,
    urls: list[str],
    endpoint: str,
    *,
    key_location: str | None = None,
    timeout: int = 10,
) -> bool:
    """
    Отправка страниц на переиндексацию по протоколу IndexNow

    Args:
        key: IndexNow ключ
        urls: Список абсолютных URL, максимум 10 000 штук
        endpoint: Endpoint поисковика
            Например:
                https://yandex.com/indexnow
                https://www.bing.com/indexnow
        key_location: URL до файла ключа, если ключ лежит не в корне сайта
            Например:
                https://example.com/indexnow/key.txt
        timeout: Тайм-аут HTTP-запроса в секундах

    Returns:
        True, если поисковик принял запрос.
        False, если запрос отправлен, но поисковик вернул ошибочный статус.

    Raises:
        IndexNowError: Если входные данные некорректные.
        httpx.HTTPError: Если не удалось выполнить HTTP-запрос.
    """

    key = key.strip()

    if not key:
        raise IndexNowError('IndexNow key is required')

    if not fullmatch(pattern=r'[a-zA-Z0-9-]{8,128}', string=key):
        raise IndexNowError('IndexNow key must contain 8-128 characters: a-z, A-Z, 0-9 or dash')

    normalized_urls = _normalize_urls(urls)

    if not normalized_urls:
        raise IndexNowError('URL list is empty')

    if len(normalized_urls) > INDEX_NOW_MAX_URLS:
        raise IndexNowError(f'URL list cannot contain more than {INDEX_NOW_MAX_URLS} URLs')

    host = _get_common_host(normalized_urls)

    payload: dict = {
        'host': host,
        'key': key,
        'urlList': normalized_urls,
    }

    if key_location:
        payload['keyLocation'] = key_location

    try:
        response = post(
            endpoint,
            json=payload,
            headers={
                'Content-Type': 'application/json; charset=utf-8',
            },
            timeout=timeout,
        )
    except HTTPError:
        logger.exception('IndexNow request failed')
        raise

    if response.status_code in INDEX_NOW_SUCCESS_STATUSES:
        return True

    logger.warning('IndexNow returned unexpected status %s', response.status_code)

    return False
