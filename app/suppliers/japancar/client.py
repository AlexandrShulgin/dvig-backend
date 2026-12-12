from typing import Any

import logging

from re import (
    DOTALL,
    compile as re_compile,
    IGNORECASE,
)
from html import unescape
from time import sleep
from uuid import uuid4
from base64 import urlsafe_b64decode
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import urljoin, parse_qs, urlparse
from collections.abc import Generator

from django.conf import settings
from django.db.models import Prefetch

from httpx import Client, Timeout, Response, HTTPTransport, TransportError, HTTPStatusError
from hishel import SqliteStorage

from suppliers.common.cache import SupplierCacheClient
from suppliers.common.client import BaseClient

from .models import JCMark, JCModel


logger = logging.getLogger(__name__)


HISHEL_CACHE_TTL = 60 * 60 * 24  # 24 часа


class APIClient(BaseClient):
    """API клиент для работы с мобильным приложением JapanCar (Google Play, v4.8.7)"""

    MAX_REQUEST_ATTEMPTS = 3

    def __init__(self) -> None:
        self.client: Client | SupplierCacheClient | None = None
        self.timeout: Timeout = Timeout(timeout=20)
        self.base_url: str = 'https://api.japancar.ru/'
        self.recreate_session()

    @staticmethod
    def get_proxy() -> str:
        proxy = BaseClient.get_proxy()
        if not proxy:
            raise RuntimeError('Для запросов JapanCar необходимо настроить прокси')
        return proxy

    @staticmethod
    def build_headers() -> dict[str, str]:
        return {
            'Accept-Encoding': 'gzip',
            'Connection': 'Keep-Alive',
            'client-type': 'android',
            'portal': 'japancar.ru',
            'uid': str(uuid4()),
            'User-Agent': 'okhttp/5.1.0',
            'X-WSSE': '',
        }

    def build_client(self) -> Client | SupplierCacheClient:
        """Создание клиента для выполнения запросов"""

        common_kwargs: dict = {
            'headers': self.build_headers(),
            'proxy': self.get_proxy(),
            'mounts': {'https://data.jc9.ru/': HTTPTransport()},
            'timeout': self.timeout,
            'follow_redirects': True,
        }

        if not settings.DEBUG:
            return Client(**common_kwargs)

        cache_path = Path(settings.BASE_DIR) / '.cache' / 'hishel' / 'japancar-v2.sqlite3'
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info('Hishel cache enabled: %s, ttl=%s seconds', cache_path, HISHEL_CACHE_TTL)

        return SupplierCacheClient(
            **common_kwargs,
            storage=SqliteStorage(
                database_path=str(cache_path),
                default_ttl=HISHEL_CACHE_TTL,
            ),
        )

    def recreate_session(self) -> None:
        if self.client is not None:
            self.client.close()

        logger.debug('Создаю новую HTTP-сессию')

        self.client = self.build_client()

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None

    def _request(self, url: str, params: dict[str, Any] | None = None) -> Response:
        """Ограничивает повторы сетевых ошибок и HTTP 503 тремя попытками"""
        for attempt in range(1, self.MAX_REQUEST_ATTEMPTS + 1):
            if self.client is None:
                self.recreate_session()
            assert self.client is not None
            try:
                response = self.client.get(url, params=params, extensions={'caching': {'ttl': HISHEL_CACHE_TTL}})
                response.raise_for_status()
                return response
            except HTTPStatusError as exc:
                if exc.response.status_code != 503 or attempt == self.MAX_REQUEST_ATTEMPTS:
                    raise
                logger.warning('JapanCar HTTP 503: попытка %s/%s, URL=%s', attempt, self.MAX_REQUEST_ATTEMPTS, url)
            except TransportError as exc:
                logger.warning(
                    'JapanCar %s: попытка %s/%s, URL=%s',
                    type(exc).__name__,
                    attempt,
                    self.MAX_REQUEST_ATTEMPTS,
                    url,
                )
                if attempt == self.MAX_REQUEST_ATTEMPTS:
                    raise
            self.close()
            sleep(attempt * 2)
        raise RuntimeError('Исчерпаны попытки запроса JapanCar')

    def request_json(self, method: str, params: dict[str, Any] | None = None) -> Any:
        return self._request(self.base_url + method, params).json()

    def request_text(self, url: str, params: dict[str, Any] | None = None) -> str:
        return self._request(url, params).text

    def request_bytes(self, url: str, params: dict[str, Any] | None = None) -> bytes:
        return self._request(url, params).content


@dataclass
class PageResult:
    count: int
    items: list[dict[str, Any]]
    raw: Any


class Crowler:
    """Краулер для сбора товаров"""

    include_without_photos = False
    PRODUCT_ID_FIELD: str = 'id'

    MARK_PARAM, MODEL_PARAM = 'mark', 'models'
    PRICE_FROM_PARAM, PRICE_TO_PARAM = 'price_from', 'price_to'
    PRICE_MIN, PRICE_MAX, PRICE_UNIT = 0, 10_000_000, 1

    MAX_PRODUCTS_PER_FILTER_SET: int = 1_000

    # Настройка лесенки цены
    PRICE_BUCKET_RANGES: tuple[tuple[int, int], ...] = (
        (0, 500),
        (501, 1000),
        (1001, 2000),
        (2001, 5000),
        (5001, 10_000),
        (10_001, 20_000),
        (20_001, 50_000),
        (50_001, 100_000),
        (100_001, 200_000),
        (200_001, 500_000),
        (500_001, 1_000_000),
        (1_000_001, 2_000_000),
        (2_000_001, 5_000_000),
        (5_000_001, 10_000_000),
    )

    # Ключи которые не нужны в итоговом dict товаров
    DELETED_KEYS: list[str] = [
        'hash',
        # 'id',
        'ids',
        'full_id',
        'vid',
        'glued',
        'up',
        'seller_id',
        'photo',
        'photos',
        'resized_photo',
        'resized_photos',
        # 'origcode',
        'barcode',
        # 'F_R',
        # 'R_L',
        # 'U_D',
        # 'O_N',
        # 'oem_code',
        # 'producer_code',
        # 'producer',
        # 'name_parts',
        # 'name_part',
        # 'code_s',  # Кажется не нужным, код их внутреннего каталога, КУЗ.010 - дверь / КУЗ.021 - крыло
        # 'remark',  # ???
        # 'note',
        # 'mark',
        # 'model',
        # 'price',
        'price_old',
        'id_s_typecurrency',
        'curr',
        'id_presence',
        'presence',
        # 'modelN',
        # 'engineN',
        # 'bodyN',
        'datein',
        'real_datein',
        # 'real_datein_t',
        'place_id',  # А если у поставщика несколько складов?
        'name_seller',
        'state',
        'gpay',
        # 'photos_count',
        'fav_type_id',
        'fav_category_id',
        'is_favorites',
        # распределить
        'contact_phone',
        'place_name',
    ]

    # Что считаем за пустое значение и отчищаем?
    EMPTY_STRING_VALUES: set[str] = {'', '-', '—', '–', 'none', 'null', 'undefined'}

    MODELS_BY_MARK: dict[str, list[str]] = None

    HTML_IMAGE_URLS_FIELD: str = 'image_urls'
    HTML_PRODUCT_URL_TEMPLATE: str = 'https://autojapan.japancar.ru/jc/view/parts_old/P{product_id}S{seller_id}.html'
    IMG_SRC_RE = re_compile(
        pattern=r"""<img\b[^>]*\bsrc\s*=\s*(?:(?P<quote>["'])(?P<quoted>.*?)(?P=quote)|(?P<unquoted>[^\s>]+))""",
        flags=IGNORECASE | DOTALL,
    )
    BAD_IMAGE_URL_MARKERS: tuple[str] = ('2026AprMon=foo',)

    def __init__(self, seller_id: int, api_client: APIClient) -> None:
        self.seller_id: int = seller_id
        self.api_client: APIClient = api_client

        self.seen_product_ids: set[Any] = set()
        self.first_page_cache: dict[tuple[tuple[str, Any], ...], PageResult] = {}
        self.product_image_urls_cache: dict[Any, list[str]] = {}

        self.MODELS_BY_MARK = self.get_models_by_mark()

    @staticmethod
    def get_models_by_mark() -> dict[str, list[str]]:
        """Получение древа марок и моделей"""

        models_queryset = (
            JCModel.objects.filter(is_active=True, vehicle_model__isnull=False)
            .only('id', 'mark_id', 'name')
            .order_by('name')
        )

        marks = (
            JCMark.objects.filter(is_active=True, vehicle_mark__isnull=False)
            .only('id', 'name')
            .prefetch_related(Prefetch(lookup='jcmodel_set', queryset=models_queryset, to_attr='prefetched_models'))
            .order_by('name')
        )

        result: dict[str, list[str]] = {}

        for mark in marks:
            mark_name: str = mark.name.upper()
            model_names: list[str] = []
            for model in mark.jcmodel_set.all():
                model_name = model.name.upper()
                model_names.append(model_name)

            if model_names:  # Убираем дубли сохраняя порядок
                result[mark_name] = list(dict.fromkeys(model_names))

        return result

    @staticmethod
    def _make_filter_key(filters: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
        return tuple(sorted(filters.items()))

    def get_estimated_total(self) -> int:
        """
        Получает примерное общее количество товаров по seller_id

        ВАЖНО:
        Это оценка по API count для корневого bucket-а.
        Фактическое количество сохранённых товаров может отличаться из-за дедупликации,
        нестабильного API, фильтров и изменений данных во время парсинга.
        """

        return self.fetch_first_page({}).count

    def fetch_page(self, filters: dict[str, Any], page: int, onpage: int = 20) -> PageResult:
        """Загрузка товаров"""

        if onpage > 50:
            raise RuntimeError(f'onpage не может быть больше 50, сейчас {onpage}')

        params: dict = {
            'sellers': str(self.seller_id),
            'w_price': 'true',
            'onlynew': 'on',
            'presence': '1',
            'photo_sizes[small]': '320x240',
            **filters,
            'page': page,
            'onpage': onpage,
        }
        if not self.include_without_photos:
            params.setdefault('w_photo', 'true')

        data: dict = self.api_client.request_json(method='partsauto/search', params=params)

        items: list[dict[str, Any]] = data.get('data') or []
        count: int = int(data.get('count') or 0)

        logger.debug('Ответ: page=%s, count=%s, items=%s, filters=%s', page, count, len(items), filters)

        return PageResult(count=count, items=items, raw=data)

    def get_products(self) -> Generator[dict[str, Any]]:
        try:
            yield from self.collect_bucket({})
        finally:
            self.api_client.close()

    def collect_bucket(
        self,
        filters: dict[str, Any],
    ) -> Generator[dict[str, Any]]:
        """
        Bucket = один набор фильтров

        Алгоритм:

        1. Делаем page=1
        2. Сразу yield-им товары из page=1
        3. Если count <= 1000, добираем страницы 2, 3, 4...
        4. Если count > 1000:
            - сначала делим по mark
            - потом по models
            - потом по price_from / price_to
        """

        first_page = self.fetch_first_page(filters)

        yield from self.yield_unique(first_page.items)

        if first_page.count == 0:
            return

        if first_page.count <= self.MAX_PRODUCTS_PER_FILTER_SET:
            yield from self.fetch_remaining_pages(
                filters=filters,
                count=first_page.count,
                already_loaded=len(first_page.items),
            )
            return

        logger.debug(
            'Bucket больше лимита: count=%s > %s, filters=%s',
            first_page.count,
            self.MAX_PRODUCTS_PER_FILTER_SET,
            filters,
        )

        child_filters = self.split_bucket(filters)

        if not child_filters:
            raise RuntimeError(
                f'Невозможно собрать все товары. '
                f'Bucket содержит {first_page.count} товаров, но его больше нельзя разделить. filters={filters}'
            )

        for child in child_filters:
            yield from self.collect_bucket(child)

    def fetch_first_page(self, filters: dict[str, Any]) -> PageResult:
        key = self._make_filter_key(filters)

        if key not in self.first_page_cache:
            self.first_page_cache[key] = self.fetch_page(filters=filters, page=1)

        return self.first_page_cache[key]

    def fetch_remaining_pages(
        self,
        filters: dict[str, Any],
        count: int,
        already_loaded: int,
    ) -> Generator[dict[str, Any]]:
        """
        Первая страница уже была получена.
        Поэтому продолжаем с page=2.
        """

        page: int = 2
        loaded: int = already_loaded

        while loaded < count:
            result: PageResult = self.fetch_page(filters=filters, page=page)

            if not result.items:
                raise RuntimeError(
                    f'API вернул пустую страницу раньше count. '
                    f'page={page}, loaded={loaded}, count={count}, filters={filters}'
                )

            yield from self.yield_unique(result.items)

            page += 1
            loaded += len(result.items)

    def split_bucket(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """
        Порядок дробления:

        1. mark
        2. models
        3. price_from / price_to
        """

        if self.MARK_PARAM not in filters:
            return self.split_by_marks(filters)

        if self.MODEL_PARAM not in filters and not self.include_without_photos:
            model_filters = self.split_by_models(filters)

            if model_filters:
                return model_filters

        return self.split_by_price(filters)

    def split_by_marks(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.MODELS_BY_MARK:
            raise RuntimeError(
                'MODELS_BY_MARK пустой. Чтобы гарантированно собрать все товары, нужен полный список mark и models'
            )

        result = [{**filters, self.MARK_PARAM: mark} for mark in self.MODELS_BY_MARK]

        logger.debug('Делю bucket по mark: %s брендов', len(result))

        return result

    def split_by_models(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        mark = filters[self.MARK_PARAM]
        models = self.MODELS_BY_MARK.get(mark, [])

        # Такого не может быть в принципе
        # if not models:
        #     logger.warning('Для mark=%s нет списка models. Перехожу к делению по цене', mark)
        #     return []

        result = [{**filters, self.MODEL_PARAM: model} for model in models]

        logger.debug('Делю mark=%s по models: %s моделей', mark, len(result))

        return result

    def split_by_price_binary(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """
        Адаптивное деление цены.

        ВАЖНО:
        Эта функция вызывается только если текущий bucket уже проверен
        и его count > MAX_PRODUCTS_PER_FILTER_SET.

        Поэтому здесь не нужно нарезать весь диапазон по мелким шагам.
        Нужно просто разделить текущий диапазон на 2 части.

        Дальше collect_bucket() сам проверит каждую половину:
        - если count <= 1000 — заберёт товары;
        - если count > 1000 — снова разделит пополам.
        """

        current_min: int = int(filters.get(self.PRICE_FROM_PARAM, self.PRICE_MIN))
        current_max: int = int(filters.get(self.PRICE_TO_PARAM, self.PRICE_MAX))

        width: int = current_max - current_min

        if width <= self.PRICE_UNIT:
            return []

        middle: float = current_min + width // 2

        if middle <= current_min or middle >= current_max:
            return []

        left: dict = {**filters, self.PRICE_FROM_PARAM: current_min, self.PRICE_TO_PARAM: middle}
        right: dict = {**filters, self.PRICE_FROM_PARAM: middle + self.PRICE_UNIT, self.PRICE_TO_PARAM: current_max}

        return [left, right]

    def split_by_price(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Надстройка над split_by_price_binary, в случае чего можно явно заменить на неё"""

        current_min: int = int(filters.get(self.PRICE_FROM_PARAM, self.PRICE_MIN))
        current_max: int = int(filters.get(self.PRICE_TO_PARAM, self.PRICE_MAX))

        result: list[dict[str, Any]] = []

        for price_from, price_to in self.PRICE_BUCKET_RANGES:
            left: int = max(current_min, price_from)
            right: int = min(current_max, price_to)

            if left > right:
                continue

            result.append({**filters, self.PRICE_FROM_PARAM: left, self.PRICE_TO_PARAM: right})

        if len(result) > 1:
            logger.debug(
                'Делю ценовой диапазон по логарифмическим bucket-ам: [%s, %s] -> %s частей, filters=%s',
                current_min,
                current_max,
                len(result),
                {
                    key: value
                    for key, value in filters.items()
                    if key not in (self.PRICE_FROM_PARAM, self.PRICE_TO_PARAM)
                },
            )
            return result

        return self.split_by_price_binary(filters)

    @staticmethod
    def decode_url_from_param(url: str, param_name: str = 'u') -> str | None:
        """Достаёт реальную ссылку на фото из параметра ?u=..."""

        parsed_url = urlparse(url)
        query_params: dict = parse_qs(parsed_url.query)

        encoded_value: str | None = query_params.get(param_name, [None])[0]
        if not encoded_value:
            return None

        try:
            encoded_value += '=' * (-len(encoded_value) % 4)
            return urlsafe_b64decode(encoded_value).decode('utf-8')
        except Exception as error:
            logger.exception(f'Не удалось декодировать image url {url}: {error}', exc_info=True)
            return None

    @classmethod
    def iter_img_srcs(cls, html: str) -> Generator[str]:
        """Проходимся по всем найденным фото"""

        for match in cls.IMG_SRC_RE.finditer(html):
            src: str = match.group('quoted') or match.group('unquoted') or ''
            src: str = unescape(src.strip())

            if src:
                yield src

    @classmethod
    def extract_image_urls_from_html(cls, html: str) -> list[str]:
        """Извлекаем ссылки на изображения из html страницы"""

        seen: set[str] = set()
        image_urls: list[str] = []

        for src in cls.iter_img_srcs(html):
            full_src: str = urljoin(base='https://autojapan.japancar.ru/', url=src)

            decoded_url = cls.decode_url_from_param(full_src)

            if not decoded_url:
                continue

            if any(marker in decoded_url for marker in cls.BAD_IMAGE_URL_MARKERS):
                continue

            if not decoded_url.startswith(('http://', 'https://')):
                continue

            if decoded_url in seen:
                continue

            seen.add(decoded_url)
            image_urls.append(decoded_url)

        return image_urls

    def fetch_product_image_urls(self, product_id: Any) -> list[str]:
        """Собираем изображения товара без watermarks"""

        if not product_id:
            return []

        if product_id in self.product_image_urls_cache:
            return self.product_image_urls_cache[product_id]

        url: str = self.HTML_PRODUCT_URL_TEMPLATE.format(product_id=product_id, seller_id=self.seller_id)

        try:
            html = self.api_client.request_text(url)
        except Exception:
            logger.warning(
                'Не удалось загрузить HTML карточки товара: product_id=%s url=%s', product_id, url, exc_info=True
            )
            self.product_image_urls_cache[product_id] = []
            return []

        image_urls = self.extract_image_urls_from_html(html)
        self.product_image_urls_cache[product_id] = image_urls

        logger.debug(
            'Фото из HTML: product_id=%s images=%s',
            product_id,
            len(image_urls),
        )

        return image_urls

    @classmethod
    def is_empty_value(cls, value: Any) -> bool:
        """
        Проверяет, нужно ли считать значение пустым.

        ВАЖНО: 0 и False не считаем пустыми, потому что это могут быть валидные данные.
        """

        if value is None:
            return True

        if isinstance(value, str):
            normalized_value = value.strip().lower()
            return normalized_value in cls.EMPTY_STRING_VALUES

        if isinstance(value, (list, tuple, set, dict)):
            return len(value) == 0

        return False

    @classmethod
    def clean_product(cls, product: dict[str, Any]) -> dict[str, Any]:
        """
        Очищает товар перед сохранением в JSONL:

        1. Удаляет ключи из DELETED_KEYS
        2. Удаляет поля с пустыми/мусорными значениями
        """

        cleaned_product: dict = dict(product)

        for deleted_key in cls.DELETED_KEYS:
            cleaned_product.pop(deleted_key, None)

        return {key: value for key, value in cleaned_product.items() if not cls.is_empty_value(value)}

    def yield_unique(self, products: list[dict[str, Any]]) -> Generator[dict[str, Any]]:
        for product in products:
            product_id = product.get(self.PRODUCT_ID_FIELD)

            if product_id in self.seen_product_ids:
                continue

            self.seen_product_ids.add(product_id)

            cleaned_product: dict = self.clean_product(product)
            if self.include_without_photos and not cleaned_product.get('photos_count'):
                photos = product.get('photos')
                if isinstance(photos, list) and photos:
                    cleaned_product['photos_count'] = len(photos)

            image_urls: list[str] = self.fetch_product_image_urls(product_id)
            if image_urls:
                cleaned_product[self.HTML_IMAGE_URLS_FIELD] = image_urls

            yield cleaned_product
