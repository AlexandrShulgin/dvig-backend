import logging

import base64

from io import BytesIO
from time import sleep
from dataclasses import dataclass
from urllib.parse import urlparse

from django.db import transaction
from django.conf import settings
from django.core.files.base import ContentFile

from PIL import Image
from httpx import Client, Cookies, Timeout

from catalog.models import Picture, Product
from suppliers.rossko.session import ROSSKO_SITE_URL, RosskoBrowserSession


logger = logging.getLogger(__name__)

ROSSKO_SOURCE = 'rossko'
_ALLOWED_IMAGE_SUFFIXES = frozenset({'jpg', 'jpeg', 'png', 'webp', 'avif', 'heic', 'heif'})
# HTTP-статусы, характерные для антибот-защиты (челлендж / rate-limit)
_ANTI_BOT_STATUSES = frozenset({401, 403, 429, 503})


class ImageDownloadError(RuntimeError):
    """Не удалось подготовить полный комплект изображений товара"""


class AntiBotBlockedError(ImageDownloadError):
    """Похоже на антибот-блокировку — имеет смысл повторить через браузер Camoufox"""


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    url: str
    filename: str
    content: bytes


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''


class ImageHTTPClient:
    """Быстрый параллельный httpx-загрузчик. Антибот-куки/UA берутся из Camoufox (см. apply_anti_bot)."""

    def __init__(self) -> None:
        self._cookies = Cookies()
        self._user_agent: str | None = None
        self._language = 'ru-RU'
        self.warmed = False
        self.client = self._build_client()

    def _build_client(self) -> Client:
        headers = {
            'Accept-Language': f'{self._language},ru;q=0.9,en;q=0.8',
            'Referer': ROSSKO_SITE_URL,
        }
        if self._user_agent:
            headers['User-Agent'] = self._user_agent
        return Client(
            timeout=Timeout(timeout=60),
            follow_redirects=True,
            headers=headers,
            cookies=self._cookies,
            http2=True,
        )

    def apply_anti_bot(
        self,
        cookies: Cookies | None,
        user_agent: str | None = None,
        language: str | None = None,
    ) -> None:
        """Проставляет антибот-куки/UA (полученные через Camoufox) и пересоздаёт httpx-клиент."""

        self.warmed = True
        changed = False
        if cookies is not None:
            self._cookies = cookies
            changed = True
        if user_agent:
            self._user_agent = user_agent
            changed = True
        if language:
            self._language = language
            changed = True
        if changed:
            self.client.close()
            self.client = self._build_client()

    def apply_browser_session(self, session: RosskoBrowserSession) -> None:
        self.apply_anti_bot(session.httpx_cookies(), session.user_agent, session.language)

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def request_bytes(self, url: str) -> bytes:
        response = self.client.get(url)
        if response.status_code in _ANTI_BOT_STATUSES:
            raise AntiBotBlockedError(f'Антибот заблокировал ({response.status_code}): {url}')

        response.raise_for_status()
        content_type = response.headers.get('content-type', '').split(';', maxsplit=1)[0].strip().lower()
        if content_type and not content_type.startswith('image/'):
            raise AntiBotBlockedError(f'Не изображение, вероятно антибот ({content_type}): {url}')

        return response.content


class BrowserImageClient:
    """Загрузчик изображений через удаленный браузер Playwright.

    Держит одну страницу браузера на весь прогон. **НЕ потокобезопасен** (Playwright sync) —
    вызывать только последовательно и только из главного потока.
    """

    def __init__(self) -> None:
        self._timeout_ms = getattr(settings, 'PLAYWRIGHT_TIMEOUT_MS', 30_000)
        self._page_cm = None
        self._page = None
        self._warmed_origins: set[str] = set()
        self.available = True

    def _get_page(self):
        if self._page is not None and getattr(self._page, 'is_closed', lambda: False)():
            self.close()
        if self._page is None:
            # локальный импорт: playwright опциональны
            from utils.browser import browser_page, BrowserServiceError

            try:
                self._page_cm = browser_page(timeout=self._timeout_ms)
                self._page = self._page_cm.__enter__()
            except BrowserServiceError:
                self.available = False
                self._page_cm = None
                self._page = None
                raise
        return self._page

    @staticmethod
    def _cookie_names(page) -> set[str]:
        return {cookie['name'] for cookie in page.context.cookies() if cookie.get('name')}

    def _warm_up(self, page, url: str) -> None:
        """Прогревает основной сайт Rossko и домен картинки в одном browser context"""

        origin = _origin_of(url)
        if not origin or origin in self._warmed_origins:
            return

        site_origin = _origin_of(ROSSKO_SITE_URL)
        if site_origin not in self._warmed_origins:
            page.goto(ROSSKO_SITE_URL, wait_until='domcontentloaded', timeout=self._timeout_ms)
            page.wait_for_timeout(2500)
            self._warmed_origins.add(site_origin)

        page.goto(url, wait_until='domcontentloaded', timeout=self._timeout_ms, referer=ROSSKO_SITE_URL)
        page.wait_for_timeout(2500)
        self._warmed_origins.add(origin)

    def harvest_cookies(self, sample_url: str) -> tuple[dict[str, str], str | None]:
        """Проходит антибот на домене картинок и отдаёт куки + User-Agent для httpx.

        Ошибка подключения (BrowserServiceError) пробрасывается; прочие сбои → пустой результат.
        """
        page = self._get_page()
        try:
            self._warm_up(page, sample_url)
            cookies = {cookie['name']: cookie['value'] for cookie in page.context.cookies() if cookie.get('name')}
            user_agent = page.evaluate('() => navigator.userAgent')
        except Exception:
            logger.warning('Camoufox: не удалось получить антибот-куки для %s', sample_url, exc_info=True)
            return {}, None
        return cookies, user_agent

    def _fetch_bytes(self, page, url: str) -> tuple[str, bytes]:
        result = page.evaluate(
            """
            async (url) => {
                const response = await fetch(url, { credentials: 'include', cache: 'no-store' });
                const buffer = await response.arrayBuffer();
                const bytes = new Uint8Array(buffer);
                let binary = '';
                const chunkSize = 32768;
                for (let i = 0; i < bytes.length; i += chunkSize) {
                    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
                }
                return {
                    ok: response.ok,
                    status: response.status,
                    contentType: (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase(),
                    body: btoa(binary),
                };
            }
            """,
            url,
        )
        if not result['ok']:
            raise ImageDownloadError(f'Camoufox fetch: HTTP {result["status"]} для {url}')
        return result['contentType'], base64.b64decode(result['body'])

    def _goto_image(self, page, url: str):
        response = page.goto(url, wait_until='load', timeout=self._timeout_ms, referer=url)
        if response is None:
            raise ImageDownloadError(f'Camoufox: пустой ответ для {url}')
        if not response.ok:
            raise ImageDownloadError(f'Camoufox: HTTP {response.status} для {url}')
        return response

    @staticmethod
    def _response_content_type(response) -> str:
        return (response.headers.get('content-type') or '').split(';', maxsplit=1)[0].strip().lower()

    def _request_bytes(self, url: str) -> bytes:
        page = self._get_page()
        self._warm_up(page, url)

        response = self._goto_image(page, url)
        content_type = self._response_content_type(response)
        if content_type.startswith('image/'):
            return response.body()

        page.wait_for_timeout(1000)
        response = self._goto_image(page, url)
        content_type = self._response_content_type(response)
        if content_type.startswith('image/'):
            return response.body()

        content_type, content = self._fetch_bytes(page, url)
        if content_type and not content_type.startswith('image/'):
            cookie_names = sorted(cookie['name'] for cookie in page.context.cookies() if cookie.get('name'))
            raise ImageDownloadError(
                f'Camoufox fetch вернул не изображение ({content_type}); cookies={cookie_names}: {url}'
            )
        return content

    def request_bytes(self, url: str) -> bytes:
        try:
            return self._request_bytes(url)
        except Exception as error:
            if not any(
                marker in str(error).lower()
                for marker in ('has been closed', 'connection closed', 'browser closed', 'target closed')
            ):
                raise
            logger.warning('Camoufox connection closed, reconnecting once')
            self.close()
            self.available = True
            sleep(1)
            return self._request_bytes(url)

    def close(self) -> None:
        if self._page_cm is not None:
            try:
                self._page_cm.__exit__(None, None, None)
            except Exception:
                logger.warning('Не удалось закрыть Camoufox image client', exc_info=True)
        self._page_cm = None
        self._page = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()


def _filename_from_url(url: str, position: int) -> str:
    path: str = urlparse(url).path
    suffix: str = path.rsplit('.', maxsplit=1)[-1].lower() if '.' in path else ''
    if suffix not in _ALLOWED_IMAGE_SUFFIXES:
        suffix = 'jpg'

    return f'rossko-{position}.{suffix}'


def _validate_image(content: bytes, url: str) -> None:
    try:
        image = Image.open(BytesIO(content))
        image.verify()
        image.close()
    except Exception as exc:
        raise ImageDownloadError(f'Некорректное изображение: {url}') from exc


def _build_downloaded(url: str, position: int, content: bytes) -> DownloadedImage:
    _validate_image(content=content, url=url)
    return DownloadedImage(url=url, filename=_filename_from_url(url=url, position=position), content=content)


def download_images(*, http_client: ImageHTTPClient, image_urls: list[str]) -> list[DownloadedImage]:
    """Скачивает весь комплект через httpx. AntiBotBlockedError пробрасывается (публикатор повторит через браузер)."""

    if not image_urls:
        raise ImageDownloadError('Нет ссылок на изображения')

    images: list[DownloadedImage] = []
    for position, url in enumerate(image_urls, start=1):
        try:
            content: bytes = http_client.request_bytes(url)
        except AntiBotBlockedError:
            raise
        except Exception as exc:
            raise ImageDownloadError(f'Не удалось скачать изображение: {url}') from exc

        images.append(_build_downloaded(url, position, content))

    return images


def download_images_via_browser(*, browser_client: BrowserImageClient, image_urls: list[str]) -> list[DownloadedImage]:
    """Fallback: качает весь комплект через браузер Camoufox (последовательно)."""

    if not image_urls:
        raise ImageDownloadError('Нет ссылок на изображения')

    images: list[DownloadedImage] = []
    for position, url in enumerate(image_urls, start=1):
        try:
            content = browser_client.request_bytes(url)
        except ImageDownloadError:
            raise
        except Exception as exc:
            raise ImageDownloadError(f'Camoufox: не удалось скачать изображение: {url}') from exc

        images.append(_build_downloaded(url, position, content))

    return images


@transaction.atomic
def replace_product_pictures(*, product: Product, images: list[DownloadedImage]) -> int:
    """Заменяет фото Rossko только после успешного создания нового комплекта"""

    if not images:
        raise ImageDownloadError('Нет подготовленных изображений')

    new_picture_ids: list[int] = []
    for position, image in enumerate(images, start=1):
        picture = Picture(product=product, source=ROSSKO_SOURCE, sort_order=position)
        picture.image.save(image.filename, ContentFile(image.content), save=False)
        picture.save()
        new_picture_ids.append(picture.id)

    Product.objects.select_for_update().get(id=product.id)
    Picture.objects.filter(product=product, source=ROSSKO_SOURCE).exclude(id__in=new_picture_ids).delete()

    return len(new_picture_ids)
