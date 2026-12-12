from django.db import transaction
from django.utils import timezone

from catalog.models import ProductStock


def retained_old_price(old_price: int | None, price: int) -> int | None:
    """Сохраняет зачёркнутую цену, только если скидка остаётся действительной"""
    return old_price if old_price is not None and old_price > price else None


def upsert_supplier_stocks(rows: list[ProductStock], *, batch_size: int = 1000) -> int:
    """Обновляет предложения и скидки, не затрагивая резервы магазина

    Существующие строки блокируются до записи, чтобы решение о скидке
    принималось по актуальной цене. Функция не снимает отсутствующие предложения:
    область и полноту снимка определяет вызывающий импорт
    """
    if not rows:
        return 0
    rows_by_key = {(row.product_id, row.warehouse_id): row for row in rows}
    with transaction.atomic():
        existing = (
            ProductStock.objects.select_for_update()
            .filter(
                product_id__in={key[0] for key in rows_by_key},
                warehouse_id__in={key[1] for key in rows_by_key},
            )
            .order_by('pk')
        )
        old_prices = {
            (product_id, warehouse_id): old_price
            for product_id, warehouse_id, old_price in existing.values_list('product_id', 'warehouse_id', 'old_price')
        }
        now = timezone.now()
        for key, row in rows_by_key.items():
            row.old_price = retained_old_price(old_prices.get(key), row.price)
            row.updated_at = now
        ProductStock.objects.bulk_create(
            list(rows_by_key.values()),
            batch_size=batch_size,
            update_conflicts=True,
            unique_fields=['product', 'warehouse'],
            update_fields=['qty', 'price', 'wholesale_price', 'old_price', 'is_active', 'updated_at'],
        )
    return len(rows_by_key)
