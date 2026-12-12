"""Сервисный слой заказов поставщикам (дропшиппинг-контур).

Поток: оплаченный клиентский заказ → `create_supplier_orders_for_order`
(группировка позиций по поставщикам виртуальных складов) →
`place_supplier_order` (оформление через провайдера или постановка
в ручную очередь, если у поставщика нет API-автоматизации).
"""

import logging

from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from order.models import Order, OrderItem
from seller.models import WarehouseTypeChoices
from suppliers.base import (
    get_supplier_provider,
    SupplierProviderError,
    SupplierProviderNotConfiguredError,
)
from common.state_machine import StateMachine
from suppliers.common.models import (
    SupplierOrder,
    SupplierOrderItem,
    SupplierOrderStatusChoices,
)


logger = logging.getLogger(__name__)

#: Переходы статуса заказа поставщику
SUPPLIER_ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    SupplierOrderStatusChoices.DRAFT: frozenset(
        {
            SupplierOrderStatusChoices.MANUAL_QUEUE,
            SupplierOrderStatusChoices.PROCESSING,
            SupplierOrderStatusChoices.SENT,
            SupplierOrderStatusChoices.ERROR,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.MANUAL_QUEUE: frozenset(
        {
            SupplierOrderStatusChoices.PROCESSING,
            SupplierOrderStatusChoices.SENT,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.ERROR: frozenset(
        {
            SupplierOrderStatusChoices.MANUAL_QUEUE,
            SupplierOrderStatusChoices.PROCESSING,
            SupplierOrderStatusChoices.SENT,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.PROCESSING: frozenset(
        {
            SupplierOrderStatusChoices.MANUAL_QUEUE,
            SupplierOrderStatusChoices.SENT,
            SupplierOrderStatusChoices.ERROR,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.SENT: frozenset(
        {
            SupplierOrderStatusChoices.CONFIRMED,
            SupplierOrderStatusChoices.SHIPPED,
            SupplierOrderStatusChoices.RECEIVED,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.CONFIRMED: frozenset(
        {
            SupplierOrderStatusChoices.SHIPPED,
            SupplierOrderStatusChoices.RECEIVED,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.SHIPPED: frozenset(
        {
            SupplierOrderStatusChoices.RECEIVED,
            SupplierOrderStatusChoices.CANCELED,
        }
    ),
    SupplierOrderStatusChoices.RECEIVED: frozenset(),
    SupplierOrderStatusChoices.CANCELED: frozenset(),
}


class SupplierOrderTransitionError(ValidationError):
    """Недопустимый переход статуса заказа поставщику"""


_status_machine = StateMachine(
    SUPPLIER_ORDER_TRANSITIONS,
    choices=SupplierOrderStatusChoices.choices,
    error_class=SupplierOrderTransitionError,
)


def can_transition(from_status: str, to_status: str) -> bool:
    """Проверяет допустимость перехода статуса заказа поставщику"""

    return _status_machine.can_transition(from_status, to_status)


@transaction.atomic
def change_supplier_order_status(
    supplier_order: SupplierOrder,
    to_status: str,
    *,
    user=None,
    comment: str = '',
) -> SupplierOrder:
    """Меняет статус заказа поставщику по таблице переходов"""

    from_status = supplier_order.status
    if from_status == to_status:
        return supplier_order

    _status_machine.validate(from_status, to_status)

    update_fields = ['status', 'updated_at']
    supplier_order.status = to_status

    if to_status == SupplierOrderStatusChoices.SENT and not supplier_order.sent_at:
        supplier_order.sent_at = timezone.now()
        update_fields.append('sent_at')
    if to_status == SupplierOrderStatusChoices.CONFIRMED and not supplier_order.confirmed_at:
        supplier_order.confirmed_at = timezone.now()
        update_fields.append('confirmed_at')
    if to_status == SupplierOrderStatusChoices.RECEIVED and not supplier_order.received_at:
        supplier_order.received_at = timezone.now()
        update_fields.append('received_at')

    supplier_order.save(update_fields=update_fields)
    logger.info(
        'SupplierOrder %s status changed: %s -> %s',
        supplier_order.pk,
        from_status,
        to_status,
        extra={'user_id': getattr(user, 'pk', None), 'comment': comment},
    )

    if to_status == SupplierOrderStatusChoices.SENT:
        # Финансы: обязательство перед поставщиком (идемпотентно). Ошибка
        # проводки не должна ломать оформление - её можно завести вручную.
        try:
            from finance.services import record_supplier_purchase

            record_supplier_purchase(supplier_order, created_by=user)
        except Exception:
            logger.exception('Failed to record supplier purchase for SupplierOrder %s', supplier_order.pk)

    return supplier_order


@transaction.atomic
def create_supplier_orders_for_order(order: Order, *, created_by=None) -> list[SupplierOrder]:
    """Создаёт черновики заказов поставщикам по позициям клиентского заказа.

    Группирует позиции по `warehouse.supplier_code` виртуальных складов.
    Позиции на собственных складах и позиции, уже привязанные к заказу
    поставщику, пропускаются. Повторный вызов идемпотентен.
    """

    items = (
        OrderItem.objects.filter(
            order=order,
            warehouse__warehouse_type=WarehouseTypeChoices.VIRTUAL,
            warehouse__supplier_code__isnull=False,
        )
        .exclude(
            supplier_order_items__supplier_order__status__in=[
                SupplierOrderStatusChoices.DRAFT,
                SupplierOrderStatusChoices.MANUAL_QUEUE,
                SupplierOrderStatusChoices.PROCESSING,
                SupplierOrderStatusChoices.SENT,
                SupplierOrderStatusChoices.CONFIRMED,
                SupplierOrderStatusChoices.SHIPPED,
                SupplierOrderStatusChoices.RECEIVED,
            ]
        )
        .select_related('product', 'product__brand', 'warehouse')
        .order_by('id')
    )

    items_by_supplier: dict[str, list[OrderItem]] = {}
    for item in items:
        items_by_supplier.setdefault(item.warehouse.supplier_code, []).append(item)

    supplier_orders: list[SupplierOrder] = []
    for supplier_code, supplier_items in items_by_supplier.items():
        supplier_order = SupplierOrder.objects.create(
            supplier_code=supplier_code,
            order=order,
            created_by=created_by,
        )
        order_items = [
            SupplierOrderItem(
                supplier_order=supplier_order,
                order_item=item,
                article=item.product.sku,
                brand_name=item.product.brand.name if item.product.brand_id else '',
                name=item.product.name[:255],
                quantity=item.quantity,
                purchase_price=item.wholesale_price_snapshot,
            )
            for item in supplier_items
        ]
        SupplierOrderItem.objects.bulk_create(order_items)
        supplier_orders.append(supplier_order)

    if supplier_orders:
        logger.info(
            'Created %s supplier order(s) for order %s',
            len(supplier_orders),
            order.number,
            extra={'supplier_codes': [so.supplier_code for so in supplier_orders]},
        )

    return supplier_orders


def place_supplier_order(supplier_order: SupplierOrder, *, user=None) -> SupplierOrder:
    """Оформляет заказ у поставщика через провайдера или ставит в ручную очередь.

    - провайдер есть и настроен → `create_order` → статус `sent` + внешний номер;
    - провайдера нет / метод не реализован / провайдер не настроен → `manual_queue`;
    - ошибка API → статус `error` с текстом ошибки (можно повторить позже).
    """

    supplier_order, provider = _start_supplier_order_placement(supplier_order, user=user)
    if provider is None:
        return supplier_order

    try:
        placement = provider.create_order(supplier_order)
    except NotImplementedError:
        return _finish_supplier_order_manual(
            supplier_order,
            user=user,
            comment='Оформление через API не реализовано',
        )
    except SupplierProviderNotConfiguredError:
        return _finish_supplier_order_manual(
            supplier_order,
            user=user,
            comment='Провайдер не настроен',
        )
    except SupplierProviderError as error:
        return _finish_supplier_order_error(supplier_order, error)

    return _finish_supplier_order_success(supplier_order, placement=placement, user=user)


@transaction.atomic
def _start_supplier_order_placement(supplier_order: SupplierOrder, *, user=None):
    """Блокирует заказ и переводит его в processing перед внешним API-вызовом"""

    supplier_order = SupplierOrder.objects.select_for_update().get(pk=supplier_order.pk)
    if supplier_order.status not in {
        SupplierOrderStatusChoices.DRAFT,
        SupplierOrderStatusChoices.MANUAL_QUEUE,
        SupplierOrderStatusChoices.ERROR,
    }:
        raise ValidationError({'status': 'Заказ поставщику уже оформлен или закрыт'})

    if not supplier_order.items.exists():
        raise ValidationError({'items': 'Заказ поставщику не содержит позиций'})

    provider = get_supplier_provider(supplier_order.supplier_code)

    if provider is None or not provider.is_configured:
        supplier_order = change_supplier_order_status(
            supplier_order,
            SupplierOrderStatusChoices.MANUAL_QUEUE,
            user=user,
            comment='Провайдер недоступен, требуется ручное оформление',
        )
        return supplier_order, None

    supplier_order.status = SupplierOrderStatusChoices.PROCESSING
    supplier_order.error_message = ''
    supplier_order.save(update_fields=['status', 'error_message', 'updated_at'])
    return supplier_order, provider


@transaction.atomic
def _finish_supplier_order_success(supplier_order: SupplierOrder, *, placement, user=None) -> SupplierOrder:
    """Фиксирует успешный ответ поставщика после внешнего API-вызова"""

    supplier_order = SupplierOrder.objects.select_for_update().get(pk=supplier_order.pk)
    if supplier_order.status != SupplierOrderStatusChoices.PROCESSING:
        logger.warning(
            'SupplierOrder %s placement succeeded, but local status is %s',
            supplier_order.pk,
            supplier_order.status,
            extra={'external_id': placement.external_id},
        )
        return supplier_order

    supplier_order.external_id = placement.external_id[:128]
    supplier_order.response_data = placement.raw_response or None
    supplier_order.error_message = ''
    supplier_order.save(update_fields=['external_id', 'response_data', 'error_message', 'updated_at'])

    return change_supplier_order_status(supplier_order, SupplierOrderStatusChoices.SENT, user=user)


@transaction.atomic
def _finish_supplier_order_manual(supplier_order: SupplierOrder, *, user=None, comment: str = '') -> SupplierOrder:
    """Возвращает processing-заказ в ручную очередь после невозможности API-оформления"""

    supplier_order = SupplierOrder.objects.select_for_update().get(pk=supplier_order.pk)
    if supplier_order.status != SupplierOrderStatusChoices.PROCESSING:
        return supplier_order

    return change_supplier_order_status(
        supplier_order,
        SupplierOrderStatusChoices.MANUAL_QUEUE,
        user=user,
        comment=comment,
    )


@transaction.atomic
def _finish_supplier_order_error(supplier_order: SupplierOrder, error: SupplierProviderError) -> SupplierOrder:
    """Фиксирует ошибку API-оформления после внешнего вызова"""

    supplier_order = SupplierOrder.objects.select_for_update().get(pk=supplier_order.pk)
    if supplier_order.status != SupplierOrderStatusChoices.PROCESSING:
        return supplier_order

    supplier_order.status = SupplierOrderStatusChoices.ERROR
    supplier_order.error_message = str(error)
    supplier_order.save(update_fields=['status', 'error_message', 'updated_at'])
    logger.warning(
        'SupplierOrder %s placement failed: %s',
        supplier_order.pk,
        error,
        extra={'supplier_code': supplier_order.supplier_code},
    )
    return supplier_order
