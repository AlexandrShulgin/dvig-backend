from typing import Any, TYPE_CHECKING

import logging

from contextlib import contextmanager
from urllib.parse import urlparse
from collections.abc import Mapping, Generator

from django.conf import settings


if TYPE_CHECKING:
    from playwright.sync_api import Page
else:
    Page = Any


logger = logging.getLogger(__name__)


class BrowserServiceError(RuntimeError):
    """Ошибка подключения или работы с Playwright"""


def _get_playwright_ws_url(endpoint_url: str | None = None) -> str:
    url = (endpoint_url or getattr(settings, 'PLAYWRIGHT_WS_URL', '')).strip()
    parsed = urlparse(url)

    if parsed.scheme not in {'ws', 'wss'} or not parsed.netloc:
        raise BrowserServiceError('PLAYWRIGHT_WS_URL должен быть ws(s) URL')

    return url


def _get_playwright_api():
    try:
        from playwright.sync_api import (
            Error as PlaywrightError,
            sync_playwright,
        )
    except ImportError as error:
        raise BrowserServiceError('Playwright не установлен. Обновите зависимости окружения.') from error

    return PlaywrightError, sync_playwright


@contextmanager
def browser_page(
    *,
    endpoint_url: str | None = None,
    timeout: int | None = None,
    user_agent: str | None = None,
    extra_http_headers: Mapping[str, str] | None = None,
) -> Generator[Page]:
    """Открывает новую страницу через удаленный Playwright server"""

    ws_url = _get_playwright_ws_url(endpoint_url)
    timeout = timeout or settings.PLAYWRIGHT_TIMEOUT_MS
    PlaywrightError, sync_playwright = _get_playwright_api()  # noqa: N806
    context_options = {}
    if user_agent:
        context_options['user_agent'] = user_agent
    if extra_http_headers:
        context_options['extra_http_headers'] = dict(extra_http_headers)

    with sync_playwright() as playwright:
        browser = None
        context = None
        try:
            browser = playwright.firefox.connect(ws_url, timeout=timeout)
            context = browser.new_context(**context_options)
            yield context.new_page()
        except PlaywrightError as error:
            raise BrowserServiceError(f'Ошибка Playwright: {error}') from error
        finally:
            if context is not None:
                try:
                    context.close()
                except PlaywrightError:
                    logger.warning('Не удалось закрыть Playwright browser context', exc_info=True)
            if browser is not None:
                try:
                    browser.close()
                except PlaywrightError:
                    logger.warning('Не удалось закрыть Playwright connection', exc_info=True)


def fetch_browser_html(
    url: str,
    *,
    wait_until: str = 'networkidle',
    timeout: int | None = None,
    endpoint_url: str | None = None,
) -> str:
    """Возвращает HTML страницы после рендера JavaScript в браузере"""

    timeout = timeout or settings.PLAYWRIGHT_TIMEOUT_MS
    with browser_page(endpoint_url=endpoint_url, timeout=timeout) as page:
        page.goto(url, wait_until=wait_until, timeout=timeout)
        return page.content()
