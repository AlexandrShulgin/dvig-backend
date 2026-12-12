from typing import Any

import logging

from time import sleep
from hashlib import sha256
from dataclasses import dataclass
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

from httpx import Cookies
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from utils.browser import browser_page, BrowserServiceError


logger = logging.getLogger(__name__)
ROSSKO_SITE_URL = 'https://ekb.rossko.ru/'
ROSSKO_SESSION_TTL = 15 * 60


@dataclass(frozen=True, slots=True)
class RosskoBrowserSession:
    cookies: list[dict[str, Any]]
    user_agent: str
    language: str = 'ru-RU'

    @property
    def authorization_session(self) -> str | None:
        return next((cookie['value'] for cookie in self.cookies if cookie.get('name') == 'auth'), None)

    def httpx_cookies(self) -> Cookies:
        cookies = Cookies()
        for cookie in self.cookies:
            cookies.set(
                cookie['name'],
                cookie['value'],
                domain=cookie.get('domain', ''),
                path=cookie.get('path', '/'),
            )
        return cookies


def _fetch_rossko_browser_session(target_url: str) -> RosskoBrowserSession:
    hostname = (urlparse(target_url).hostname or '').lower()
    if hostname != 'rossko.ru' and not hostname.endswith('.rossko.ru'):
        raise ValueError('Сессию Rossko можно использовать только для доменов rossko.ru')

    timeout = settings.PLAYWRIGHT_TIMEOUT_MS
    with browser_page(timeout=timeout) as page:
        page.goto(ROSSKO_SITE_URL, wait_until='domcontentloaded', timeout=timeout)
        page.wait_for_timeout(2500)
        if target_url.rstrip('/') != ROSSKO_SITE_URL.rstrip('/'):
            page.goto(target_url, wait_until='domcontentloaded', timeout=timeout, referer=ROSSKO_SITE_URL)
            page.wait_for_timeout(2500)
        cookies = [item for item in page.context.cookies() if item.get('name')]
        user_agent = page.evaluate('() => navigator.userAgent')
        language = page.evaluate('() => navigator.language')

    logger.info('Camoufox: обновлена сессия Rossko, cookies=%s', ', '.join(sorted(c['name'] for c in cookies)))
    return RosskoBrowserSession(cookies=cookies, user_agent=user_agent, language=language)


def get_rossko_browser_session(
    target_url: str = ROSSKO_SITE_URL,
    *,
    force_refresh: bool = False,
) -> RosskoBrowserSession:
    """Возвращает общую Camoufox-сессию Rossko с ленивым обновлением по TTL"""

    origin = urlparse(target_url)
    cache_key = f'rossko:browser-session:v2:{sha256(f"{origin.scheme}://{origin.netloc}".encode()).hexdigest()[:12]}'
    if not force_refresh and (payload := cache.get(cache_key)):
        return RosskoBrowserSession(**payload)

    for attempt in range(1, 4):
        try:
            session = _fetch_rossko_browser_session(target_url)
            break
        except BrowserServiceError as error:
            if not isinstance(error.__cause__, PlaywrightTimeoutError) or attempt == 3:
                raise
            delay = 5 * attempt
            logger.warning('Таймаут сессии Rossko: попытка %s/3, повтор через %s с', attempt, delay)
            sleep(delay)
    cache.set(
        cache_key,
        {'cookies': session.cookies, 'user_agent': session.user_agent, 'language': session.language},
        ROSSKO_SESSION_TTL,
    )
    return session
