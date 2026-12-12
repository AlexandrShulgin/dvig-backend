from logging import getLogger

from decimal import ROUND_HALF_UP
from itertools import batched
from collections import Counter

from django.db import transaction
from django.utils import timezone

from slugify import slugify

from seller.models import Seller, Warehouse, WarehouseTypeChoices
from catalog.models import Picture, Product, ProductStock, normalize_product_sku
from suppliers.pricing import calc_price
from suppliers.common.stocks import upsert_supplier_stocks
from suppliers.common.normalizers import normalize_product_name

from .images import copy_catalog_pictures
from .models import FAStock, FAProduct


def get_catalog_warehouses():
    return Warehouse.objects.filter(warehouse_type=WarehouseTypeChoices.VIRTUAL, supplier_code='forum_auto')


def _describe_stock_conflicts(source, conflicts):
    """Описывает конфликтующие связи с ограничением объёма сообщения для лога ETL"""

    lines = [
        'Несколько предложений ForumAuto связаны с одним товаром и складом каталога; проверьте связи',
        f'Конфликтующих пар: {len(conflicts)}; показаны первые 20 пар, до 10 предложений на пару',
    ]
    for product_id, warehouse_id in sorted(conflicts)[:20]:
        lines.append(
            f'Каталог: Product #{product_id}, Warehouse #{warehouse_id}; '
            f'предложений: {conflicts[product_id, warehouse_id]}'
        )
        offers = (
            source.filter(product__product_id=product_id, warehouse__warehouse_id=warehouse_id)
            .order_by('pk')
            .values(
                'id',
                'product_id',
                'product__external_id',
                'product__brand__name',
                'product__article',
                'warehouse_id',
                'warehouse__name',
                'quantity',
                'wholesale_price',
            )[:10]
        )
        lines.extend(
            (
                f'  FAStock #{offer["id"]}, FAProduct #{offer["product_id"]}, '
                f'external_id={offer["product__external_id"]}, бренд={offer["product__brand__name"]!r}, '
                f'артикул={offer["product__article"]!r}, FAWarehouse #{offer["warehouse_id"]} '
                f'({offer["warehouse__name"]!r}), количество={offer["quantity"]}, опт={offer["wholesale_price"]}'
            )
            for offer in offers
        )
    return '\n'.join(lines)


@transaction.atomic
def sync_catalog_stocks(*, product_ids=None, warehouse_ids=None, logger=None):
    """Обновляет только остатки ForumAuto, включая исчезнувшие из Excel товары"""

    warehouses = get_catalog_warehouses()
    if warehouse_ids is not None:
        warehouses = warehouses.filter(pk__in=warehouse_ids)
    stocks = ProductStock.objects.filter(warehouse__in=warehouses, product__seller_id=1)
    source = FAStock.objects.filter(
        product__product__isnull=False,
        product__product__seller_id=1,
        warehouse__warehouse__in=warehouses,
        warehouse__warehouse__is_active=True,
        warehouse__is_active=True,
        product__is_active=True,
        is_active=True,
        quantity__gt=0,
    )
    if product_ids is not None:
        stocks = stocks.filter(product_id__in=product_ids)
        source = source.filter(product__product_id__in=product_ids)
    rows = list(source.values('product__product_id', 'warehouse__warehouse_id', 'quantity', 'wholesale_price'))
    keys = Counter((row['product__product_id'], row['warehouse__warehouse_id']) for row in rows)
    conflicts = {key: count for key, count in keys.items() if count > 1}
    if conflicts:
        (logger or getLogger(__name__)).warning(
            '%s\nКонфликтующие остатки исключены из публикации и сделаны недоступными',
            _describe_stock_conflicts(source, conflicts),
        )
    log = logger or getLogger(__name__)
    stale = stocks.exclude(qty=0, is_active=False).order_by('pk')
    last_pk = 0
    while stock_batch := list(stale.filter(pk__gt=last_pk).values_list('pk', 'product_id', 'warehouse_id')[:1000]):
        stale_ids = [
            pk
            for pk, product_id, warehouse_id in stock_batch
            if (product_id, warehouse_id) not in keys or (product_id, warehouse_id) in conflicts
        ]
        if stale_ids:
            stocks.filter(pk__in=stale_ids).update(qty=0, is_active=False, updated_at=timezone.now())
            log.info(
                'Остатки каталога ForumAuto: отключено %s исчезнувших или конфликтующих предложений', len(stale_ids)
            )
        last_pk = stock_batch[-1][0]
    saved = 0
    for row_batch in batched(rows, 1000, strict=False):
        updated = [
            ProductStock(
                product_id=row['product__product_id'],
                warehouse_id=row['warehouse__warehouse_id'],
                qty=row['quantity'],
                price=calc_price(row['wholesale_price']).price,
                wholesale_price=int(row['wholesale_price'].quantize(1, rounding=ROUND_HALF_UP)),
                is_active=True,
            )
            for row in row_batch
            if (row['product__product_id'], row['warehouse__warehouse_id']) not in conflicts
        ]
        saved += upsert_supplier_stocks(updated)
        log.info('Остатки каталога ForumAuto: сохранено %s из %s', saved, len(rows) - sum(conflicts.values()))
    return saved


@transaction.atomic
def publish_product(source, seller, *, logger=None):
    """Связывает артикул с каталогом, сохраняя существующее описание и фотографии"""

    sku = normalize_product_sku(source.article)
    if not source.name.strip() or not sku:
        return None
    product, created = Product.objects.get_or_create(
        seller=seller,
        brand_id=source.brand.brand_id,
        sku_normalized=sku,
        defaults={
            'sku': source.article,
            'name': normalize_product_name(source.name, grammatical_form=source.part_type.grammatical_form),
            'slug': slugify(source.name)[:255] or str(source.external_id),
            'category_id': source.part_type.category_id,
            'part_type': source.part_type,
            'description': source.applicability,
            'is_active': True,
        },
    )
    FAProduct.objects.filter(pk=source.pk).update(product=product, updated_at=timezone.now())
    if source.product_id and source.product_id != product.pk:
        sync_catalog_stocks(product_ids=[source.product_id], logger=logger)
    source.product = product
    return product, created


def publish_products(*, product_ids=None, progress_callback=None, logger=None):
    seller = Seller.objects.get(pk=1)
    products = FAProduct.objects.filter(
        is_active=True, brand__brand__isnull=False, part_type__isnull=False
    ).select_related('brand', 'part_type', 'product')
    in_stock = FAStock.objects.filter(
        quantity__gt=0,
        is_active=True,
        warehouse__is_active=True,
        warehouse__warehouse__in=get_catalog_warehouses().filter(is_active=True),
    ).values('product_id')
    products = products.filter(pk__in=in_stock)
    stats = {'published': 0, 'created': 0, 'skipped': 0}
    if product_ids is None:
        selections = [(None, products)]
        total = products.count()
    else:
        selections = [
            (id_batch, products.filter(pk__in=id_batch))
            for id_batch in batched(dict.fromkeys(product_ids), 1000, strict=False)
        ]
        total = sum(len(id_batch) for id_batch, _ in selections)
    processed = 0
    stocks_updated = 0
    for id_batch, selection in selections:
        for source_batch in batched(selection.iterator(chunk_size=1000), 1000, strict=False):
            picture_product_ids = set(
                Picture.objects.filter(
                    product_id__in=[source.product_id for source in source_batch if source.product_id],
                    source='forum_auto',
                ).values_list('product_id', flat=True)
            )
            for source in source_batch:
                sku = normalize_product_sku(source.article)
                if (
                    source.product_id
                    and source.product.seller_id == seller.id
                    and source.product.brand_id == source.brand.brand_id
                    and source.product.sku_normalized == sku
                ):
                    result = source.product, False
                else:
                    result = publish_product(source, seller, logger=logger)
                if result is None:
                    stats['skipped'] += 1
                else:
                    has_pictures = result[0].id in picture_product_ids
                    if not has_pictures and not result[1]:
                        has_pictures = Picture.objects.filter(product=result[0], source='forum_auto').exists()
                    if not has_pictures:
                        copy_catalog_pictures(source)
                        picture_product_ids.add(result[0].id)
                    stats['published'] += 1
                    stats['created'] += int(result[1])
                if id_batch is None:
                    processed += 1
                if progress_callback and id_batch is None:
                    progress_callback(processed, total)
        if id_batch is not None:
            linked = FAProduct.objects.filter(pk__in=id_batch).values('product_id')
            stocks_updated += sync_catalog_stocks(product_ids=linked, logger=logger)
            processed += len(id_batch)
            if progress_callback:
                progress_callback(processed, total)
    if product_ids is None:
        stocks_updated = sync_catalog_stocks(logger=logger)
    stats['stocks_updated'] = stocks_updated
    return stats
