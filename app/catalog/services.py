"""Сервисы работы с остатками каталога.

Семантика резервирования:

- при размещении заказа остаток резервируется (`reserved_qty` увеличивается);
- при отмене заказа или отклонении позиции резерв освобождается;
- когда физическая единица покидает склад (первое движение FulfillmentUnit
  из статуса `created`), резерв списывается вместе с остатком (`commit`).

Все функции работают со строками `ProductStock`, заблокированными через
`select_for_update`, поэтому вызывать их нужно внутри `transaction.atomic`.
"""

import logging

from django.core.exceptions import ValidationError
from django.contrib.gis.db.models.functions import Distance

from .models import Product, ProductStock


logger = logging.getLogger(__name__)


class InsufficientStockError(ValidationError):
    """Недостаточно свободного остатка для резервирования"""


def lock_stock_rows(stock_ids: list[int]) -> dict[int, ProductStock]:
    """Блокирует строки остатков в стабильном порядке (защита от deadlock)"""

    rows = (
        ProductStock.objects.select_for_update()
        .select_related('product', 'product__seller', 'warehouse')
        .filter(id__in=stock_ids)
        .order_by('id')
    )
    return {row.id: row for row in rows}


def lock_stock_row(*, product_id: int, warehouse_id: int) -> ProductStock | None:
    """Блокирует строку остатка по товару и складу, если она существует"""

    return ProductStock.objects.select_for_update().filter(product_id=product_id, warehouse_id=warehouse_id).first()


def reserve_stock(stock: ProductStock, quantity: int) -> None:
    """Резервирует количество на заблокированной строке остатка"""

    if quantity < 1:
        raise InsufficientStockError({'quantity': 'Количество должно быть больше нуля'})

    if stock.available_qty < quantity:
        raise InsufficientStockError(
            {
                'quantity': (
                    f'Недостаточно товара «{stock.product}» на складе «{stock.warehouse}»: '
                    f'доступно {stock.available_qty}, запрошено {quantity}'
                )
            }
        )

    stock.reserved_qty += quantity
    stock.save(update_fields=['reserved_qty', 'updated_at'])


def release_stock(stock: ProductStock, quantity: int) -> None:
    """Освобождает резерв на заблокированной строке остатка"""

    if quantity < 1:
        return

    new_reserved = max(stock.reserved_qty - quantity, 0)
    if new_reserved != stock.reserved_qty:
        stock.reserved_qty = new_reserved
        stock.save(update_fields=['reserved_qty', 'updated_at'])


def get_available_stocks_for_product(
    product: Product,
    *,
    destination=None,
    quantity: int = 1,
):
    """Возвращает доступные остатки товара, отсортированные по близости к точке назначения.

    `destination` - geometry-точка (например, `city.location`). Если она не
    задана, остатки сортируются по цене. Остатки с неизвестным количеством
    (`qty is NULL`) считаются недоступными - как в `ProductStock.available_qty`.
    """

    queryset = ProductStock.objects.available(quantity=quantity).filter(product=product).select_related('warehouse')

    if destination is not None:
        return queryset.annotate(distance=Distance('warehouse__location', destination)).order_by(
            'distance', 'price', 'id'
        )

    return queryset.order_by('price', 'id')


def pick_nearest_stock(
    product: Product,
    *,
    destination=None,
    quantity: int = 1,
) -> ProductStock | None:
    """Возвращает лучший остаток товара: ближайший к точке назначения с достаточным количеством"""

    return get_available_stocks_for_product(product, destination=destination, quantity=quantity).first()


def commit_stock(stock: ProductStock, quantity: int) -> None:
    """Списывает резерв и физический остаток (товар покинул склад)"""

    if quantity < 1:
        return

    update_fields = ['reserved_qty', 'updated_at']
    stock.reserved_qty = max(stock.reserved_qty - quantity, 0)
    if stock.qty is not None:
        stock.qty = max(stock.qty - quantity, 0)
        update_fields.append('qty')

    stock.save(update_fields=update_fields)
