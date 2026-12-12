import logging

import operator

from functools import reduce
from itertools import islice
from collections import defaultdict
from dataclasses import dataclass
from collections.abc import Callable
from concurrent.futures import as_completed, ThreadPoolExecutor

from django.db import transaction
from django.db.models import Q, Count, QuerySet

from slugify import slugify

from catalog.models import (
    Picture,
    Product,
    ProductStock,
    ProductAnalogue,
    normalize_product_sku,
    ProductRelationTypeChoices,
)
from catalog.fitments import publish_supplier_fitments
from suppliers.pricing import calc_price
from suppliers.common.stocks import upsert_supplier_stocks
from suppliers.common.publication import upsert_supplier_product

from .images import (
    download_images,
    DownloadedImage,
    ImageHTTPClient,
    AUTOTRADE_SOURCE,
    ImageDownloadError,
    replace_product_pictures,
)
from .models import ATPart, ATStock, ATProperty, ATPartRelationTypeChoices
from .normalizers import normalize_part_name
from .attribute_sync import get_default_condition_choice, sync_autotrade_product_attributes


logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int, int], None]

# Сколько изображений скачивать параллельно
_IMAGE_DOWNLOAD_WORKERS = 8

# Размер чанка для батчевого resolve продуктов (ограничивает длину OR-запроса)
_PRODUCT_RESOLVE_CHUNK = 300

# Сколько товаров обрабатывать за одну итерацию (загрузка данных + фото + публикация)
_PUBLISH_CHUNK_SIZE = 100


@dataclass(slots=True)
class PublishStats:
    processed: int = 0
    published: int = 0
    skipped: int = 0
    products_created: int = 0
    stocks_updated: int = 0
    attributes_updated: int = 0
    fitments_updated: int = 0
    pictures_updated: int = 0
    analogues_synced: int = 0


@dataclass(slots=True)
class PartPublishResult:
    created: bool = False
    stocks_updated: int = 0
    attributes_updated: int = 0
    fitments_updated: int = 0
    pictures_updated: int = 0


def build_product_sku(*, part: ATPart) -> str:
    return part.vendor_code[:64]


def build_slug(name: str, fallback: str) -> str:
    slug = slugify(name)[:128].strip('-')
    return slug or slugify(fallback)[:128].strip('-') or fallback.lower()[:128]


def get_publishable_parts_queryset():
    return (
        ATPart.objects.filter(
            brand__brand__isnull=False,
            part_type__part_type__isnull=False,
            is_active=True,
        )
        .select_related(
            'brand__brand',
            'part_type__part_type__category',
            'country_of_origin__attribute_choice__attribute',
            'product__seller',
            'product__brand',
        )
        .prefetch_related('product__pictures')
        .order_by('updated_at')
    )


def _group_stocks_by_part(part_ids: list[int]) -> dict[int, list[ATStock]]:
    stocks_by_part: dict[int, list[ATStock]] = defaultdict(list)
    stocks = (
        ATStock.objects.filter(
            part_id__in=part_ids,
            is_active=True,
            warehouse__warehouse__isnull=False,
            warehouse__warehouse__supplier_code='autotrade',
        )
        .select_related(
            'warehouse',
            'warehouse__warehouse',
            'warehouse__warehouse__seller_branch',
            'warehouse__warehouse__seller_branch__seller',
        )
        .order_by('part_id', 'warehouse_id')
    )

    for stock in stocks:
        stocks_by_part[stock.part_id].append(stock)

    return stocks_by_part


def _group_properties_by_part(part_ids: list[int]) -> dict[int, list[ATProperty]]:
    properties_by_part: dict[int, list[ATProperty]] = defaultdict(list)
    properties = (
        ATProperty.objects.filter(
            part_id__in=part_ids,
            is_active=True,
            key__attribute__isnull=False,
        )
        .select_related(
            'key',
            'key__attribute',
            'key__attribute__unit',
        )
        .order_by('part_id', 'key_id')
    )

    for property_value in properties:
        properties_by_part[property_value.part_id].append(property_value)

    return properties_by_part


def _get_publishable_stocks(stocks: list[ATStock]) -> list[ATStock]:
    return [s for s in stocks if s.warehouse.warehouse_id and s.warehouse.warehouse.seller_branch_id]


def _batch_resolve_products(
    parts: list[ATPart],
    stocks_by_part: dict[int, list[ATStock]],
) -> dict[int, Product | None]:
    """Возвращает part_id → Product или None (None = нет записи в БД, нужно создать).

    Быстрый путь: если part.product уже соответствует (seller, brand, sku) — берём без запроса.
    Медленный путь: батчевый SELECT для частей без кеша (чанки по _PRODUCT_RESOLVE_CHUNK).
    """
    result: dict[int, Product | None] = {}
    to_resolve: list[tuple[int, int, int, str]] = []  # (part_id, seller_id, brand_id, sku_normalized)

    for part in parts:
        publishable = _get_publishable_stocks(stocks_by_part.get(part.id, []))
        if not publishable:
            # Нет маппинга склада → для нового товара определить продавца невозможно.
            # Для существующего — возвращаем закешированный объект, чтобы обновить метаданные.
            result[part.id] = part.product if part.product_id else None
            continue

        seller = publishable[0].warehouse.warehouse.seller_branch.seller
        sku_normalized = normalize_product_sku(build_product_sku(part=part))

        # Быстрый путь: проверяем кешированный part.product
        if (
            part.product_id
            and part.product.seller_id == seller.id
            and part.product.brand_id == part.brand.brand_id
            and part.product.sku_normalized == sku_normalized
        ):
            result[part.id] = part.product
        else:
            to_resolve.append((part.id, seller.id, part.brand.brand_id, sku_normalized))

    if to_resolve:
        found: dict[tuple[int, int, str], Product] = {}
        for i in range(0, len(to_resolve), _PRODUCT_RESOLVE_CHUNK):
            chunk = to_resolve[i : i + _PRODUCT_RESOLVE_CHUNK]
            filter_q = reduce(
                operator.or_,
                [Q(seller_id=sid, brand_id=bid, sku_normalized=sku) for _, sid, bid, sku in chunk],
            )
            found.update(
                {
                    (p.seller_id, p.brand_id, p.sku_normalized): p
                    for p in Product.objects.filter(filter_q).select_related('seller')
                }
            )

        for part_id, seller_id, brand_id, sku_normalized in to_resolve:
            result[part_id] = found.get((seller_id, brand_id, sku_normalized))

    return result


def _batch_picture_counts(product_ids: list[int]) -> dict[int, int]:
    """Один запрос вместо product.pictures.filter(source='autotrade').count() на каждый товар."""
    counts: dict[int, int] = dict.fromkeys(product_ids, 0)
    for row in (
        Picture.objects.filter(product_id__in=product_ids, source=AUTOTRADE_SOURCE)
        .values('product_id')
        .annotate(n=Count('id'))
    ):
        counts[row['product_id']] = row['n']
    return counts


def _download_images_parallel(
    parts: list[ATPart],
    products_by_part: dict[int, Product | None],
    picture_counts: dict[int, int],
    http_client: ImageHTTPClient,
) -> dict[int, list[DownloadedImage] | ImageDownloadError]:
    """Скачивает изображения для всех нуждающихся в этом частей параллельно.

    Возвращает part_id → список изображений или ImageDownloadError (если скачать не удалось).
    Части без изображений или не требующие обновления — отсутствуют в результате.
    """
    to_download: dict[int, list[str]] = {}
    for part in parts:
        image_urls = part.image_urls or []
        if not image_urls:
            continue
        product = products_by_part.get(part.id)
        is_new = product is None
        current_count = picture_counts.get(product.id, 0) if product else 0
        if is_new or current_count != len(image_urls):
            to_download[part.id] = image_urls

    if not to_download:
        return {}

    results: dict[int, list[DownloadedImage] | ImageDownloadError] = {}

    def _do_download(part_id: int, urls: list[str]):
        try:
            return part_id, download_images(http_client=http_client, image_urls=urls)
        except ImageDownloadError as exc:
            return part_id, exc

    with ThreadPoolExecutor(max_workers=_IMAGE_DOWNLOAD_WORKERS) as pool:
        futures = {pool.submit(_do_download, pid, urls): pid for pid, urls in to_download.items()}
        for future in as_completed(futures):
            pid, res = future.result()
            results[pid] = res

    return results


def _resolve_seller_and_stocks(
    stocks: list[ATStock],
    product: Product | None,
    part_id: int,
) -> tuple | None:
    """Определяет продавца и фильтрует остатки по его складам.

    Возвращает (seller, publishable_stocks) или None если товар нужно пропустить.
    """
    publishable_stocks = _get_publishable_stocks(stocks)

    if not publishable_stocks:
        if product is None:
            logger.info('AutoTrade товар %s пропущен: нет маппинга склада и нет товара в каталоге', part_id)
            return None
        # Нет маппинга склада, но товар уже есть — обновим только метаданные (без остатков)
        return product.seller, publishable_stocks

    seller = publishable_stocks[0].warehouse.warehouse.seller_branch.seller
    if product is not None:
        seller = product.seller
        publishable_stocks = [
            s for s in publishable_stocks if s.warehouse.warehouse.seller_branch.seller_id == seller.id
        ]
        if not publishable_stocks:
            logger.info('AutoTrade товар %s пропущен: нет остатков для продавца товара %s', part_id, product.id)
            return None

    return seller, publishable_stocks


def _resolve_images(
    downloaded_images: list[DownloadedImage] | ImageDownloadError | None,
    *,
    part_id: int,
) -> list[DownloadedImage] | None:
    """Разбирает результат предзагрузки изображений, не блокируя публикацию"""

    if downloaded_images is None:
        return None
    if isinstance(downloaded_images, ImageDownloadError):
        logger.warning('Фото AutoTrade товара %s не обновлены, публикация остатков продолжена', part_id)
        return None
    return downloaded_images


def _publish_part(
    *,
    part: ATPart,
    stocks: list[ATStock],
    properties: list[ATProperty],
    pre_resolved_product: Product | None,
    downloaded_images: list[DownloadedImage] | ImageDownloadError | None,
    default_condition_choice,
    category_attr_cache: dict,
) -> PartPublishResult | None:
    catalog_brand = part.brand.brand
    catalog_part_type = part.part_type.part_type

    if not catalog_brand or not catalog_part_type:
        logger.info('AutoTrade товар %s пропущен: не заполнены связи brand/part_type', part.id)
        return None

    seller_and_stocks = _resolve_seller_and_stocks(stocks, pre_resolved_product, part.id)
    if seller_and_stocks is None:
        return None
    seller, publishable_stocks = seller_and_stocks

    resolved_images = _resolve_images(downloaded_images, part_id=part.id)

    with transaction.atomic():
        product_name = (
            normalize_part_name(
                part.name,
                grammatical_form=catalog_part_type.grammatical_form,
            )
            or part.name
        )
        if len(product_name) > 255:
            logger.warning(
                'AutoTrade товар %s пропущен: название слишком длинное (%d символов)', part.id, len(product_name)
            )
            return None

        sku = build_product_sku(part=part)
        product_defaults = {
            'brand': catalog_brand,
            'category': catalog_part_type.category,
            'part_type': catalog_part_type,
            'sku': sku,
            'name': product_name,
            'slug': build_slug(product_name, fallback=sku),
            'description': part.description,
            'is_original': True,
            'is_discounted': part.discounted,
            'is_active': True,
        }

        product, created = upsert_supplier_product(
            product=pre_resolved_product,
            seller=seller,
            catalog_brand=catalog_brand,
            sku=sku,
            product_defaults=product_defaults,
        )

        result = PartPublishResult(created=created)

        # Батчевый upsert остатков (один запрос вместо N update_or_create).
        # Если publishable_stocks пуст (склад не замаплен), остатки не трогаем.
        if publishable_stocks:
            upsert_supplier_stocks(
                [
                    ProductStock(
                        product=product,
                        warehouse=s.warehouse.warehouse,
                        qty=s.quantity_unpacked,
                        price=calc_price(s.whole_price).price,
                        wholesale_price=s.whole_price,
                        is_active=True,
                    )
                    for s in publishable_stocks
                ],
            )
            result.stocks_updated = len(publishable_stocks)

        if resolved_images:
            result.pictures_updated = replace_product_pictures(product=product, images=resolved_images)

        result.attributes_updated = sync_autotrade_product_attributes(
            product=product,
            part=part,
            properties=properties,
            condition_choice=default_condition_choice,
            category_attr_cache=category_attr_cache,
        )

        cars = part.applicability.select_related('vehicle_generation', 'vehicle_body__generation')
        candidates = []
        for car in cars:
            generation = car.vehicle_generation or (car.vehicle_body.generation if car.vehicle_body_id else None)
            if generation:
                candidates.append({'generation': generation, 'body': car.vehicle_body})
        result.fitments_updated = publish_supplier_fitments(
            product=product, source='autotrade', source_id=str(part.pk), candidates=candidates
        )

        if part.product_id != product.id:
            part.product = product
            part.save(update_fields=['product', 'updated_at'])

    return result


def link_autotrade_vehicles():
    """Связывает только однозначные точные названия справочников AutoTrade"""

    from vehicle.models import Mark, Model, Generation

    from .models import ATCar, ATMark, ATModel

    def normalize(value):
        return ' '.join(value.casefold().split())

    marks = defaultdict(list)
    for mark in Mark.objects.filter(is_active=True).only('id', 'name'):
        marks[normalize(mark.name)].append(mark.pk)
    marked = 0
    for mark in ATMark.objects.filter(vehicle_mark__isnull=True, is_active=True).iterator():
        matches = marks.get(normalize(mark.name), [])
        if len(matches) == 1:
            marked += ATMark.objects.filter(pk=mark.pk, vehicle_mark__isnull=True).update(vehicle_mark_id=matches[0])

    models = defaultdict(list)
    for model in Model.objects.filter(is_active=True).only('id', 'mark_id', 'name'):
        models[(model.mark_id, normalize(model.name))].append(model.pk)
    linked = 0
    for model in (
        ATModel.objects.filter(vehicle_model__isnull=True, mark__vehicle_mark__isnull=False, is_active=True)
        .select_related('mark')
        .iterator()
    ):
        matches = models.get((model.mark.vehicle_mark_id, normalize(model.name)), [])
        if len(matches) == 1:
            linked += ATModel.objects.filter(pk=model.pk, vehicle_model__isnull=True).update(
                vehicle_model_id=matches[0]
            )
    generations = defaultdict(list)
    for generation in Generation.objects.filter(is_active=True).prefetch_related('stages'):
        generations[(generation.model_id, normalize(generation.name))].append(generation)
        if generation.number and normalize(generation.name) != str(generation.number):
            generations[(generation.model_id, str(generation.number))].append(generation)
    linked_cars = 0
    cars = ATCar.objects.filter(
        is_active=True,
        vehicle_generation__isnull=True,
        vehicle_body__isnull=True,
        model__vehicle_model__isnull=False,
    ).select_related('model')
    for car in cars.iterator(chunk_size=500):
        matches = generations.get((car.model.vehicle_model_id, normalize(car.generation or '')), [])
        if len(matches) != 1:
            continue
        generation = matches[0]
        stages = [stage for stage in generation.stages.all() if stage.is_active]
        if not stages or car.year_from > min(stage.from_year for stage in stages):
            continue
        if car.year_to is not None and any(stage.to_year is None or stage.to_year > car.year_to for stage in stages):
            continue
        linked_cars += ATCar.objects.filter(
            pk=car.pk, vehicle_generation__isnull=True, vehicle_body__isnull=True
        ).update(vehicle_generation_id=generation.pk)
    return {'marks_linked': marked, 'models_linked': linked, 'cars_linked': linked_cars}


def sync_autotrade_fitments(parts):
    """Публикует сопоставленные автомобили для уже созданных товаров"""

    stats = {'processed': 0, 'fitments': 0, 'unmapped_cars': 0}
    parts = parts.select_related('product').prefetch_related(
        'applicability__vehicle_generation', 'applicability__vehicle_body__generation'
    )
    for part in parts.iterator(chunk_size=100):
        stats['processed'] += 1
        candidates = []
        for car in part.applicability.all():
            generation = car.vehicle_generation or (car.vehicle_body.generation if car.vehicle_body_id else None)
            if generation:
                candidates.append({'generation': generation, 'body': car.vehicle_body})
            else:
                stats['unmapped_cars'] += 1
        stats['fitments'] += publish_supplier_fitments(
            product=part.product, source='autotrade', source_id=str(part.pk), candidates=candidates
        )
    return stats


def _publish_chunk(
    chunk: list[ATPart],
    *,
    http_client: ImageHTTPClient,
    default_condition_choice,
    category_attr_cache: dict,
    stats: PublishStats,
    progress_callback: ProgressCallback | None,
    chunk_offset: int,
    total: int,
) -> None:
    """Публикует один чанк товаров: загрузка данных → скачивание фото → публикация.

    chunk_offset — индекс первого товара чанка в общем списке (для progress_callback).
    """
    part_ids = [part.id for part in chunk]

    stocks_by_part = _group_stocks_by_part(part_ids)
    properties_by_part = _group_properties_by_part(part_ids)
    products_by_part = _batch_resolve_products(chunk, stocks_by_part)

    resolved_product_ids = [p.id for p in products_by_part.values() if p is not None]
    picture_counts = _batch_picture_counts(resolved_product_ids) if resolved_product_ids else {}

    # Скачиваем фото только для этого чанка, не удерживая всё в памяти сразу
    images_by_part = _download_images_parallel(
        parts=chunk,
        products_by_part=products_by_part,
        picture_counts=picture_counts,
        http_client=http_client,
    )

    for local_idx, part in enumerate(chunk, start=1):
        try:
            try:
                result = _publish_part(
                    part=part,
                    stocks=stocks_by_part.get(part.id, []),
                    properties=properties_by_part.get(part.id, []),
                    pre_resolved_product=products_by_part.get(part.id),
                    downloaded_images=images_by_part.get(part.id),
                    default_condition_choice=default_condition_choice,
                    category_attr_cache=category_attr_cache,
                )
            except ImageDownloadError:
                stats.skipped += 1
                logger.warning('Не удалось подготовить фото AutoTrade товара %s', part.id, exc_info=True)
                continue

            if result is None:
                stats.skipped += 1
                continue

            stats.published += 1
            stats.products_created += int(result.created)
            stats.stocks_updated += result.stocks_updated
            stats.attributes_updated += result.attributes_updated
            stats.fitments_updated += result.fitments_updated
            stats.pictures_updated += result.pictures_updated
        finally:
            if progress_callback:
                progress_callback(chunk_offset + local_idx, total)


def sync_autotrade_product_analogues(parts: list[ATPart], *, delete_incoming: bool = True) -> int:
    """Синхронизирует ProductAnalogue (source='autotrade') из связей AutoTrade.

    Принимает список ATPart с prefetch_related('outgoing_relations') и product_id != None.
    Cross/replace пишет в обоих направлениях и пересобирает. Related пишет только
    product → related и не удаляет старые записи. delete_incoming нужен для полного
    пересчёта, при инкрементальном API-обновлении удаляем только исходящие.

    Возвращает количество созданных записей.
    """
    parts_with_product = [p for p in parts if p.product_id]
    if not parts_with_product:
        return 0

    source = 'autotrade'
    # Только товары самих обрабатываемых запчастей (не их аналогов)
    source_product_ids: set[int] = {p.product_id for p in parts_with_product}
    desired_relations: set[tuple[int, int, str]] = set()

    for part in parts_with_product:
        for relation in part.outgoing_relations.all():
            analogue_part = relation.to_part
            if not analogue_part.product_id or analogue_part.product_id == part.product_id:
                continue

            if relation.relation_type == ATPartRelationTypeChoices.RELATED:
                desired_relations.add((part.product_id, analogue_part.product_id, ProductRelationTypeChoices.RELATED))
                continue

            relation_type = (
                ProductRelationTypeChoices.REPLACE
                if relation.relation_type == ATPartRelationTypeChoices.REPLACE
                else ProductRelationTypeChoices.CROSS
            )
            # Оба направления: product→analogue и analogue→product
            desired_relations.add((part.product_id, analogue_part.product_id, relation_type))
            desired_relations.add((analogue_part.product_id, part.product_id, relation_type))

    with transaction.atomic():
        stale_queryset = ProductAnalogue.objects.filter(
            source=source,
            relation_type__in=(ProductRelationTypeChoices.CROSS, ProductRelationTypeChoices.REPLACE),
        )
        if delete_incoming:
            stale_queryset = stale_queryset.filter(
                Q(product_id__in=source_product_ids) | Q(analogue_id__in=source_product_ids)
            )
        else:
            stale_queryset = stale_queryset.filter(product_id__in=source_product_ids)
        stale_queryset.delete()
        records = [
            ProductAnalogue(
                product_id=product_id,
                analogue_id=analogue_id,
                source=source,
                relation_type=relation_type,
            )
            for product_id, analogue_id, relation_type in desired_relations
        ]
        if records:
            ProductAnalogue.objects.bulk_create(records, ignore_conflicts=True)

    return len(records)


def publish_autotrade_parts(
    parts,
    *,
    http_client=None,
    progress_callback: ProgressCallback | None = None,
    chunk_size: int = _PUBLISH_CHUNK_SIZE,
) -> PublishStats:
    """Публикует товары AutoTrade в каталог порциями по chunk_size.

    Для каждого чанка: загрузка остатков/свойств → резолв продуктов →
    параллельное скачивание фото → публикация. Это ограничивает потребление
    памяти и даёт видимый прогресс после каждой порции.

    category_attr_cache и default_condition_choice разделяются между всеми
    чанками, чтобы не делать лишних запросов к БД.
    """
    if isinstance(parts, QuerySet):
        total = parts.count()
        parts_iterator = parts.iterator(chunk_size=chunk_size)
    else:
        total = len(parts)
        parts_iterator = iter(parts)

    stats = PublishStats(processed=total)
    if not total:
        return stats

    # Один запрос на весь прогон — результат разделяется между чанками
    default_condition_choice = get_default_condition_choice()
    category_attr_cache: dict = {}

    should_close_client = http_client is None
    http_client = http_client or ImageHTTPClient()

    try:
        chunk_start = 0
        while chunk := list(islice(parts_iterator, chunk_size)):
            _publish_chunk(
                chunk,
                http_client=http_client,
                default_condition_choice=default_condition_choice,
                category_attr_cache=category_attr_cache,
                stats=stats,
                progress_callback=progress_callback,
                chunk_offset=chunk_start,
                total=total,
            )
            chunk_start += len(chunk)
    finally:
        if should_close_client:
            http_client.close()

    return stats
