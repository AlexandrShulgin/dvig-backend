from itertools import batched

from django.db import transaction
from django.utils import timezone
from django.db.models import F, Q, Exists, OuterRef

from slugify import slugify

from seller.models import Seller, Warehouse, WarehouseTypeChoices
from catalog.models import Product, PartType, ProductStock, normalize_product_sku
from suppliers.pricing import calc_price
from suppliers.common.stocks import upsert_supplier_stocks
from suppliers.common.normalizers import normalize_product_name

from .models import SMPrice, SMProduct


def get_catalog_warehouses():
    return Warehouse.objects.filter(warehouse_type=WarehouseTypeChoices.VIRTUAL, supplier_code='shatem')


def get_sellable_prices():
    """Отбирает рублёвые предложения, которые можно заказать поштучно"""
    return SMPrice.objects.filter(
        is_active=True,
        product__is_active=True,
        product__brand__is_active=True,
        warehouse__is_active=True,
        warehouse__warehouse__in=get_catalog_warehouses().filter(is_active=True),
        currency_code='RUB',
        quantity_available__gt=0,
        price_value__gt=0,
        product__minimum_order_quantity=1,
        minimum=1,
        multiplicity=1,
    ).filter(Q(maximum__isnull=True) | Q(maximum__gte=F('quantity_available')))


@transaction.atomic
def sync_catalog_stocks(*, product_ids=None, warehouse_ids=None):
    """Применяет текущие предложения Шате-М и снимает исчезнувшие, сохраняя резервы"""
    warehouses = get_catalog_warehouses()
    if warehouse_ids is not None:
        warehouses = warehouses.filter(pk__in=warehouse_ids)
    stocks = ProductStock.objects.filter(warehouse__in=warehouses, product__seller_id=1)
    prices = get_sellable_prices().filter(product__product__seller_id=1, warehouse__warehouse__in=warehouses)
    if product_ids is not None:
        stocks = stocks.filter(product_id__in=product_ids)
        prices = prices.filter(product__product_id__in=product_ids)
    rows = list(prices.values('product__product_id', 'warehouse__warehouse_id', 'quantity_available', 'price_value'))
    keys = {(row['product__product_id'], row['warehouse__warehouse_id']) for row in rows}
    if len(keys) != len(rows):
        raise ValueError('Несколько предложений Шате-М связаны с одним товаром и складом каталога; проверьте связи')
    stocks.update(qty=0, is_active=False, updated_at=timezone.now())
    return upsert_supplier_stocks(
        [
            ProductStock(
                product_id=row['product__product_id'],
                warehouse_id=row['warehouse__warehouse_id'],
                qty=row['quantity_available'],
                wholesale_price=row['price_value'],
                price=calc_price(row['price_value']).price,
                is_active=True,
            )
            for row in rows
        ]
    )


@transaction.atomic
def publish_product(source, seller, part_type):
    """Связывает товар по продавцу, бренду и нормализованному артикулу без перезаписи контента"""
    sku = normalize_product_sku(source.article)
    if not sku or not source.name.strip():
        return None
    product, created = Product.objects.get_or_create(
        seller=seller,
        brand_id=source.brand.brand_id,
        sku_normalized=sku,
        defaults={
            'sku': source.article,
            'name': normalize_product_name(source.name, grammatical_form=part_type.grammatical_form),
            'slug': slugify(source.name)[:255] or f'shatem-{source.pk}',
            'category_id': part_type.category_id,
            'part_type': part_type,
            'description': source.extended_description or source.description,
            'is_active': True,
        },
    )
    previous_id = source.product_id
    SMProduct.objects.filter(pk=source.pk).update(product=product, updated_at=timezone.now())
    source.product = product
    if previous_id and previous_id != product.pk:
        sync_catalog_stocks(product_ids=[previous_id])
    return product, created


def publish_products(*, product_ids=None, progress_callback=None):
    """Публикует сопоставленные товары чанками, затем синхронизирует предложения выбранной области"""
    seller = Seller.objects.get(pk=1)
    part_type = PartType.objects.select_related('category').get(pk=1)
    products = SMProduct.objects.filter(is_active=True, brand__is_active=True, brand__brand__isnull=False)
    products = (
        products.annotate(has_stock=Exists(get_sellable_prices().filter(product_id=OuterRef('pk'))))
        .filter(has_stock=True)
        .select_related('brand', 'product')
        .order_by('pk')
    )
    stats = {'published': 0, 'created': 0, 'skipped': 0, 'stocks_updated': 0}
    selections = [None] if product_ids is None else batched(dict.fromkeys(product_ids), 1000, strict=False)
    total = products.count() if product_ids is None else len(set(product_ids))
    processed = 0
    for ids in selections:
        selection = products if ids is None else products.filter(pk__in=ids)
        for source in selection.iterator(chunk_size=1000):
            if (
                source.product_id
                and source.product.seller_id == seller.pk
                and source.product.brand_id == source.brand.brand_id
                and source.product.sku_normalized == normalize_product_sku(source.article)
            ):
                result = source.product, False
            else:
                result = publish_product(source, seller, part_type)
            if result is None:
                stats['skipped'] += 1
            else:
                stats['published'] += 1
                stats['created'] += int(result[1])
            if ids is None:
                processed += 1
                if progress_callback:
                    progress_callback(processed, total)
        if ids is not None:
            linked = SMProduct.objects.filter(pk__in=ids, product__isnull=False).values('product_id')
            stats['stocks_updated'] += sync_catalog_stocks(product_ids=linked)
            processed += len(ids)
            if progress_callback:
                progress_callback(processed, total)
    if product_ids is None:
        stats['stocks_updated'] = sync_catalog_stocks()
    return stats
