import logging

import operator

from decimal import Decimal, ROUND_HALF_UP
from functools import reduce
from itertools import batched
from collections import defaultdict
from dataclasses import dataclass
from collections.abc import Sized, Callable
from concurrent.futures import as_completed, ThreadPoolExecutor

from django.db import transaction
from django.utils import timezone
from django.db.models import Q, Count, Exists, OuterRef, QuerySet

from slugify import slugify

from catalog.oem import parse_oem_codes
from seller.models import Seller
from utils.browser import BrowserServiceError
from catalog.models import Picture, Product, ProductStock, normalize_product_sku
from suppliers.pricing import calc_price
from suppliers.common.stocks import retained_old_price, upsert_supplier_stocks
from suppliers.rossko.session import get_rossko_browser_session
from suppliers.common.normalizers import normalize_product_name
from suppliers.common.publication import upsert_supplier_product

from .images import (
    ROSSKO_SOURCE,
    download_images,
    DownloadedImage,
    ImageHTTPClient,
    BrowserImageClient,
    ImageDownloadError,
    AntiBotBlockedError,
    replace_product_pictures,
    download_images_via_browser,
)
from .models import RSStock, RSProduct, RSWarehouse
from .attribute_sync import get_characteristics_by_product, sync_rossko_product_attributes


logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int, int], None]

# Сколько изображений скачивать параллельно
_IMAGE_DOWNLOAD_WORKERS = 8
# Ограничение длины OR-запроса при батчевом resolve товаров
_PRODUCT_RESOLVE_CHUNK = 300
# Сколько товаров обрабатывать за одну итерацию (resolve + фото + публикация)
_PUBLISH_CHUNK_SIZE = 25
# Сколько связанных товаров обрабатывать за одну итерацию при синке остатков
_STOCK_SYNC_CHUNK_SIZE = 500
# Сколько остатков записывать за один bulk-запрос
_STOCK_WRITE_BATCH_SIZE = 1000
# Товары поставщиков публикуются от имени единственного продавца — нашего магазина (ДВИГ.Ру).
PUBLISH_SELLER_ID = 1


class RosskoPublishError(Exception):
    """Ошибка публикации товаров Rossko в каталог"""


@dataclass(slots=True)
class PublishStats:
    processed: int = 0
    published: int = 0
    skipped: int = 0
    products_created: int = 0
    stocks_updated: int = 0
    stocks_deactivated: int = 0
    pictures_updated: int = 0
    attributes_updated: int = 0


@dataclass(slots=True)
class ProductPublishResult:
    created: bool = False
    stocks_updated: int = 0
    stocks_deactivated: int = 0
    pictures_updated: int = 0
    attributes_updated: int = 0


def get_publish_seller() -> Seller:
    """Продавец, под которым публикуются товары Rossko — единственный продавец (наш магазин)."""

    try:
        return Seller.objects.get(pk=PUBLISH_SELLER_ID)
    except Seller.DoesNotExist as exc:
        raise RosskoPublishError(f'Продавец для публикации не найден (id={PUBLISH_SELLER_ID})') from exc


def get_publishable_products_queryset():
    """Товары Rossko, готовые к созданию или обновлению в каталоге."""

    publishable_stocks = RSStock.objects.filter(
        product_id=OuterRef('pk'),
        is_active=True,
        inventory__gt=0,
        warehouse__warehouse__isnull=False,
    )

    return (
        RSProduct.objects.filter(
            is_active=True,
            brand__brand__isnull=False,
            market_group__part_type__isnull=False,
        )
        .annotate(has_publishable_stock=Exists(publishable_stocks))
        .filter(Q(product__isnull=False) | Q(has_publishable_stock=True))
        .select_related('brand__brand', 'market_group__part_type__category', 'product')
        .defer('raw_crosses', 'characteristics', 'facts', 'synthetic_groups')
        .order_by('updated_at')
    )


def build_product_sku(*, product: RSProduct) -> str:
    return product.article[:64]


def build_slug(name: str, fallback: str) -> str:
    slug = slugify(name)[:255].strip('-')
    return slug or slugify(fallback)[:255].strip('-') or fallback.lower()[:255]


def _group_stocks_by_product(product_ids: list[int]) -> dict[int, list[RSStock]]:
    """rs_product_id → остатки на замапленных складах с положительным наличием."""

    stocks_by_product: dict[int, list[RSStock]] = defaultdict(list)
    stocks = (
        RSStock.objects.filter(
            product_id__in=product_ids,
            is_active=True,
            inventory__gt=0,
            warehouse__warehouse__isnull=False,
        )
        .select_related('warehouse', 'warehouse__warehouse')
        .order_by('product_id', 'warehouse_id')
    )
    for stock in stocks:
        stocks_by_product[stock.product_id].append(stock)

    return stocks_by_product


def _batch_resolve_products(products: list[RSProduct], seller: Seller) -> dict[int, Product | None]:
    """rs_product_id → Product или None (None = нужно создать).

    Быстрый путь — закешированный product с совпадающим (seller, brand, sku).
    Медленный — батчевый SELECT по (brand, sku_normalized) в рамках одного продавца.
    """
    result: dict[int, Product | None] = {}
    to_resolve: list[tuple[int, int, str]] = []  # (rs_product_id, catalog_brand_id, sku_normalized)

    for product in products:
        catalog_brand = product.brand.brand
        sku_normalized = normalize_product_sku(build_product_sku(product=product))

        if (
            product.product_id
            and product.product.seller_id == seller.id
            and product.product.brand_id == catalog_brand.id
            and product.product.sku_normalized == sku_normalized
        ):
            result[product.id] = product.product
        else:
            to_resolve.append((product.id, catalog_brand.id, sku_normalized))

    if to_resolve:
        found: dict[tuple[int, str], Product] = {}
        for i in range(0, len(to_resolve), _PRODUCT_RESOLVE_CHUNK):
            chunk = to_resolve[i : i + _PRODUCT_RESOLVE_CHUNK]
            filter_q = reduce(operator.or_, [Q(brand_id=brand_id, sku_normalized=sku) for _, brand_id, sku in chunk])
            found.update(
                {(p.brand_id, p.sku_normalized): p for p in Product.objects.filter(filter_q, seller_id=seller.id)}
            )

        for rs_product_id, brand_id, sku_normalized in to_resolve:
            result[rs_product_id] = found.get((brand_id, sku_normalized))

    return result


def _batch_picture_counts(product_ids: list[int]) -> dict[int, int]:
    """Один запрос вместо product.pictures.filter(source='rossko').count() на каждый товар."""

    counts: dict[int, int] = dict.fromkeys(product_ids, 0)
    for row in (
        Picture.objects.filter(product_id__in=product_ids, source=ROSSKO_SOURCE)
        .values('product_id')
        .annotate(n=Count('id'))
    ):
        counts[row['product_id']] = row['n']
    return counts


def _download_images_parallel(  # noqa: C901
    products: list[RSProduct],
    products_by_rs_id: dict[int, Product | None],
    picture_counts: dict[int, int],
    http_client: ImageHTTPClient,
) -> dict[int, list[DownloadedImage] | ImageDownloadError]:
    """Гибрид: httpx параллельно (с антибот-кукой Camoufox), заблокированные — через браузер Camoufox.

    ВАЖНО: Camoufox (Playwright sync) держит активный event-loop, поэтому её сессия открывается и
    закрывается ВНУТРИ этой функции — до возврата в публикатор, где идут ORM-операции. Иначе Django
    бросает SynchronousOnlyOperation. Внутри этой функции ORM-операций нет.
    """

    to_download: dict[int, list[str]] = {}
    for product in products:
        image_urls = product.image_urls or []
        if not image_urls:
            continue
        catalog_product = products_by_rs_id.get(product.id)
        is_new = catalog_product is None
        current_count = picture_counts.get(catalog_product.id, 0) if catalog_product else 0
        if is_new or current_count != len(image_urls):
            to_download[product.id] = image_urls

    if not to_download:
        return {}

    browser_client: BrowserImageClient | None = None
    try:
        try:
            http_client.apply_browser_session(get_rossko_browser_session())
        except BrowserServiceError as error:
            http_client.warmed = True
            logger.warning('Camoufox недоступна для прогрева cookies, качаю напрямую: %s', error)

        results: dict[int, list[DownloadedImage] | ImageDownloadError] = {}
        blocked: dict[int, list[str]] = {}

        def _do_download(rs_product_id: int, urls: list[str]):
            try:
                return rs_product_id, download_images(http_client=http_client, image_urls=urls)
            except ImageDownloadError as exc:
                return rs_product_id, exc

        with ThreadPoolExecutor(max_workers=_IMAGE_DOWNLOAD_WORKERS) as pool:
            futures = {pool.submit(_do_download, rs_id, urls): rs_id for rs_id, urls in to_download.items()}
            for future in as_completed(futures):
                rs_id, res = future.result()
                if isinstance(res, AntiBotBlockedError):
                    blocked[rs_id] = to_download[rs_id]
                else:
                    results[rs_id] = res

        # Fallback: заблокированные качаем через браузер Camoufox последовательно (главный поток, не в пуле).
        if blocked:
            logger.info('Camoufox fallback: %s товаров заблокированы httpx, качаю через браузер', len(blocked))
            if browser_client is None:
                browser_client = BrowserImageClient()
            for rs_id, urls in blocked.items():
                if not browser_client.available:
                    results[rs_id] = AntiBotBlockedError('Camoufox недоступна для fallback')
                    continue
                try:
                    results[rs_id] = download_images_via_browser(browser_client=browser_client, image_urls=urls)
                except ImageDownloadError as exc:
                    results[rs_id] = exc

        return results
    finally:
        # Закрываем Camoufox ДО возврата — чтобы её event-loop не мешал ORM в публикаторе.
        if browser_client is not None:
            browser_client.close()


def _resolve_images(
    downloaded: list[DownloadedImage] | ImageDownloadError | None,
    *,
    rs_product_id: int,
) -> list[DownloadedImage] | None:
    """Разбирает результат предзагрузки изображений, не блокируя публикацию"""

    if downloaded is None:
        return None
    if isinstance(downloaded, ImageDownloadError):
        logger.warning('Фото Rossko товара %s не обновлены, публикация продолжена', rs_product_id)
        return None
    return downloaded


def wholesale_rubles(value) -> int:
    """Оптовая цена в целых рублях: округление половины вверх, а не floor-усечение копеек."""

    return int(Decimal(value).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _build_product_stocks(product: Product, stocks: list[RSStock]) -> list[ProductStock]:
    rows: list[ProductStock] = []
    for stock in stocks:
        catalog_warehouse = stock.warehouse.warehouse
        if catalog_warehouse is None:
            continue

        calculation = calc_price(stock.base_price)
        if calculation is None or calculation.price <= 0:
            continue

        rows.append(
            ProductStock(
                product=product,
                warehouse=catalog_warehouse,
                qty=stock.inventory,
                price=calculation.price,
                wholesale_price=wholesale_rubles(stock.base_price),
                is_active=True,
            )
        )
    return rows


def _publish_product(
    *,
    product: RSProduct,
    stocks: list[RSStock],
    pre_resolved_product: Product | None,
    downloaded_images: list[DownloadedImage] | ImageDownloadError | None,
    seller: Seller,
    characteristics: list | None = None,
    category_attr_cache: dict | None = None,
    rossko_warehouse_ids: set[int] | None = None,
) -> ProductPublishResult | None:
    catalog_brand = product.brand.brand
    catalog_part_type = product.market_group.part_type if product.market_group_id else None
    if not catalog_brand or not catalog_part_type:
        logger.info('Rossko товар %s пропущен: не заполнены связи brand/part_type', product.id)
        return None

    publishable_stocks = [stock for stock in stocks if stock.warehouse.warehouse_id]
    is_new_product = pre_resolved_product is None

    if is_new_product and not publishable_stocks:
        logger.info('Rossko товар %s пропущен: нет остатков на замапленных складах', product.id)
        return None

    resolved_images = _resolve_images(downloaded_images, rs_product_id=product.id)

    with transaction.atomic():
        product_name = (
            normalize_product_name(
                product.name,
                grammatical_form=catalog_part_type.grammatical_form,
            )
            or ''
        )
        if not product_name:
            logger.info('Rossko товар %s пропущен: пустое название', product.id)
            return None
        if len(product_name) > 255:
            logger.warning('Rossko товар %s пропущен: название длиннее 255 символов', product.id)
            return None

        sku = build_product_sku(product=product)
        product_defaults = {
            'brand': catalog_brand,
            'category': catalog_part_type.category,
            'part_type': catalog_part_type,
            'sku': sku,
            'oem': (product.oem_number or '')[:32],
            'oem_codes': parse_oem_codes(product.oem_number or ''),
            'name': product_name,
            'slug': build_slug(product_name, fallback=sku),
            'description': product.description,
            'is_original': product.is_original,
            'is_active': True,
        }

        catalog_product, created = upsert_supplier_product(
            product=pre_resolved_product,
            seller=seller,
            catalog_brand=catalog_brand,
            sku=sku,
            product_defaults=product_defaults,
        )
        result = ProductPublishResult(created=created)

        stock_rows = _build_product_stocks(catalog_product, publishable_stocks)
        if stock_rows:
            upsert_supplier_stocks(
                stock_rows,
            )
            result.stocks_updated = len(stock_rows)

        # Гасим ProductStock на Rossko-складах, которых больше нет в текущем наборе
        # (позиция ушла из фида/склада или наличие обнулилось).
        if rossko_warehouse_ids:
            current_warehouse_ids = {row.warehouse_id for row in stock_rows}
            stale_stocks = ProductStock.objects.filter(
                product=catalog_product,
                warehouse_id__in=rossko_warehouse_ids,
                is_active=True,
            ).exclude(warehouse_id__in=current_warehouse_ids)
            result.stocks_deactivated = stale_stocks.update(qty=0, is_active=False, updated_at=timezone.now())

        if resolved_images:
            result.pictures_updated = replace_product_pictures(product=catalog_product, images=resolved_images)

        result.attributes_updated = sync_rossko_product_attributes(
            product=catalog_product,
            characteristics=characteristics or [],
            category_attr_cache=category_attr_cache,
        )

        if product.product_id != catalog_product.id:
            product.product = catalog_product
            product.save(update_fields=['product', 'updated_at'])

    return result


def _publish_chunk(
    chunk: list[RSProduct],
    *,
    seller: Seller,
    http_client: ImageHTTPClient,
    stats: PublishStats,
    progress_callback: ProgressCallback | None,
    chunk_offset: int,
    total: int,
    category_attr_cache: dict,
    rossko_warehouse_ids: set[int],
) -> None:
    product_ids = [product.id for product in chunk]
    stocks_by_product = _group_stocks_by_product(product_ids)
    characteristics_by_product = get_characteristics_by_product(product_ids)
    products_by_rs_id = _batch_resolve_products(chunk, seller)

    resolved_ids = [product.id for product in products_by_rs_id.values() if product is not None]
    picture_counts = _batch_picture_counts(resolved_ids) if resolved_ids else {}
    images_by_rs_id = _download_images_parallel(chunk, products_by_rs_id, picture_counts, http_client)

    for local_idx, product in enumerate(chunk, start=1):
        try:
            try:
                result = _publish_product(
                    product=product,
                    stocks=stocks_by_product.get(product.id, []),
                    pre_resolved_product=products_by_rs_id.get(product.id),
                    downloaded_images=images_by_rs_id.get(product.id),
                    seller=seller,
                    characteristics=characteristics_by_product.get(product.id, []),
                    category_attr_cache=category_attr_cache,
                    rossko_warehouse_ids=rossko_warehouse_ids,
                )
            except ImageDownloadError:
                stats.skipped += 1
                logger.warning('Не удалось подготовить фото Rossko товара %s', product.id, exc_info=True)
                continue

            if result is None:
                stats.skipped += 1
                continue

            stats.published += 1
            stats.products_created += int(result.created)
            stats.stocks_updated += result.stocks_updated
            stats.stocks_deactivated += result.stocks_deactivated
            stats.pictures_updated += result.pictures_updated
            stats.attributes_updated += result.attributes_updated
        finally:
            if progress_callback:
                progress_callback(chunk_offset + local_idx, total)


def publish_rossko_products(
    products,
    *,
    http_client: ImageHTTPClient | None = None,
    progress_callback: ProgressCallback | None = None,
    chunk_size: int = _PUBLISH_CHUNK_SIZE,
    total: int | None = None,
) -> PublishStats:
    """Публикует товары Rossko в каталог порциями по chunk_size.

    Для каждого чанка: загрузка остатков → резолв товаров → параллельное скачивание фото →
    публикация. Продавец фиксированный (ДВИГ.Ру), см. get_publish_seller.
    """
    if total is None:
        if isinstance(products, QuerySet):
            total = products.count()
        elif isinstance(products, Sized):
            total = len(products)
        else:
            raise ValueError('total is required for product iterators')
    stats = PublishStats(processed=total)
    if not total:
        return stats

    seller = get_publish_seller()
    # Разделяется между чанками: {category_id: set[attr_id]} — меньше запросов CategoryAttribute.
    category_attr_cache: dict = {}
    # Каталожные склады, замапленные на склады Rossko — только их остатки гасим при публикации.
    rossko_warehouse_ids = set(
        RSWarehouse.objects.filter(warehouse__isnull=False).values_list('warehouse_id', flat=True)
    )

    should_close_client = http_client is None
    http_client = http_client or ImageHTTPClient()
    product_iterator = products.iterator(chunk_size=chunk_size) if isinstance(products, QuerySet) else iter(products)
    try:
        for chunk_start, chunk in enumerate(batched(product_iterator, chunk_size, strict=False)):
            _publish_chunk(
                list(chunk),
                seller=seller,
                http_client=http_client,
                stats=stats,
                progress_callback=progress_callback,
                chunk_offset=chunk_start * chunk_size,
                total=total,
                category_attr_cache=category_attr_cache,
                rossko_warehouse_ids=rossko_warehouse_ids,
            )
    finally:
        if should_close_client:
            http_client.close()

    return stats


@dataclass(slots=True)
class StockSyncStats:
    products_processed: int = 0
    stocks_created: int = 0
    stocks_updated: int = 0
    stocks_deactivated: int = 0


def sync_linked_product_stocks(  # noqa: C901
    *,
    rs_product_ids: list[int] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> StockSyncStats:
    """Синхронизирует изменения RSStock (остаток и цены) в ProductStock связанных товаров каталога.

    Лёгкий аналог публикации: карточку/фото/атрибуты не трогает, только остатки —
    поэтому его можно гонять после каждого импорта фида. Работает по товарам Rossko,
    уже связанным с каталогом (RSProduct.product), и только по замапленным Rossko-складам.
    Активный ProductStock на Rossko-складе, не подтверждённый активным RSStock
    с положительным остатком, гасится (qty=0, is_active=False) — так закрываются
    и пропавшие из фида позиции, и товары, пропущенные публикатором.
    """
    stats = StockSyncStats()

    rossko_warehouse_ids = set(
        RSWarehouse.objects.filter(warehouse__isnull=False).values_list('warehouse_id', flat=True)
    )
    if not rossko_warehouse_ids:
        return stats

    linked = RSProduct.objects.filter(is_active=True, product__isnull=False)
    if rs_product_ids:
        linked = linked.filter(id__in=rs_product_ids)

    pairs: list[tuple[int, int]] = list(linked.values_list('id', 'product_id'))
    total = len(pairs)
    stats.products_processed = total

    for chunk_start in range(0, total, _STOCK_SYNC_CHUNK_SIZE):
        chunk = pairs[chunk_start : chunk_start + _STOCK_SYNC_CHUNK_SIZE]
        catalog_product_ids = {product_id for _, product_id in chunk}
        stocks_by_rs_product = _group_stocks_by_product([rs_id for rs_id, _ in chunk])

        # (catalog_product_id, warehouse_id) → (qty, price, wholesale_price)
        desired: dict[tuple[int, int], tuple[int, int, int]] = {}
        for rs_id, product_id in chunk:
            for stock in stocks_by_rs_product.get(rs_id, []):
                calculation = calc_price(stock.base_price)
                if calculation is None or calculation.price <= 0:
                    continue
                desired[(product_id, stock.warehouse.warehouse_id)] = (
                    int(stock.inventory),
                    calculation.price,
                    wholesale_rubles(stock.base_price),
                )

        existing_by_key = {
            (row.product_id, row.warehouse_id): row
            for row in ProductStock.objects.filter(
                product_id__in=catalog_product_ids,
                warehouse_id__in=rossko_warehouse_ids,
            )
        }

        now = timezone.now()
        to_create: list[ProductStock] = []
        to_update: list[ProductStock] = []
        to_deactivate: list[ProductStock] = []

        for key, (qty, price, wholesale_price) in desired.items():
            row = existing_by_key.get(key)
            if row is None:
                product_id, warehouse_id = key
                to_create.append(
                    ProductStock(
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                        qty=qty,
                        price=price,
                        wholesale_price=wholesale_price,
                        is_active=True,
                    )
                )
            elif (row.qty, row.price, row.wholesale_price, row.is_active) != (qty, price, wholesale_price, True):
                row.qty, row.price, row.wholesale_price = qty, price, wholesale_price
                row.old_price = retained_old_price(row.old_price, price)
                row.is_active, row.updated_at = True, now
                to_update.append(row)

        for key, row in existing_by_key.items():
            if key not in desired and (row.is_active or row.qty):
                row.qty, row.is_active, row.updated_at = 0, False, now
                to_deactivate.append(row)

        if to_create:
            upsert_supplier_stocks(
                to_create,
                batch_size=_STOCK_WRITE_BATCH_SIZE,
            )
        if to_update or to_deactivate:
            ProductStock.objects.bulk_update(
                [*to_update, *to_deactivate],
                fields=['qty', 'price', 'wholesale_price', 'old_price', 'is_active', 'updated_at'],
                batch_size=_STOCK_WRITE_BATCH_SIZE,
            )

        stats.stocks_created += len(to_create)
        stats.stocks_updated += len(to_update)
        stats.stocks_deactivated += len(to_deactivate)

        if progress_callback:
            progress_callback(min(chunk_start + len(chunk), total), total)

    return stats
