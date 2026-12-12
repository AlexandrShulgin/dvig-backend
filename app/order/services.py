"""Сервисный слой заказов.

Доменные операции с заказами выполняются только здесь:

- `place_order` — создание заказа с резервированием остатков в одной транзакции;
- `change_order_status` — переходы статуса по явной таблице переходов;
- `cancel_order` — отмена с освобождением резервов;
- `sync_order_after_items_change` — пересчёт итогов, единиц выполнения и
  резервов после ручного изменения позиций (например, в админке).
"""

import logging

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from django.db.models import Q, QuerySet
from django.core.exceptions import ValidationError

from catalog.services import (
    commit_stock,
    release_stock,
    reserve_stock,
    lock_stock_row,
    lock_stock_rows,
)
from common.state_machine import StateMachine

from .models import (
    Order,
    OrderItem,
    OrderCargoPlace,
    OrderStatusChoices,
    DeliveryTypeChoices,
    OrderItemStatusChoices,
    CARRIER_DELIVERY_METHODS,
)
from .destination import change_pickup_point  # noqa: F401


logger = logging.getLogger(__name__)


def get_public_order(order_id: int, *, queryset: QuerySet[Order]) -> Order | None:
    queryset = queryset.filter(is_active=True)
    return queryset.filter(number=order_id).first() or queryset.filter(pk=order_id).first()


class OrderTransitionError(ValidationError):
    """Недопустимый переход статуса заказа"""


class OrderHardDeleteError(ValidationError):
    """Заказ нельзя удалить полностью без риска задеть связанные данные"""


#: Явная таблица допустимых переходов статуса заказа.
#: Любой переход, которого нет в таблице, запрещён.
ORDER_STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    OrderStatusChoices.NEW: frozenset(
        {
            OrderStatusChoices.CONFIRMED,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.CONFIRMED: frozenset(
        {
            OrderStatusChoices.ASSEMBLING,
            OrderStatusChoices.AWAITING_ASSEMBLY,
            OrderStatusChoices.READY_FOR_PICKUP,
            OrderStatusChoices.READY_TO_SHIP,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.ASSEMBLING: frozenset(
        {
            OrderStatusChoices.AWAITING_ASSEMBLY,
            OrderStatusChoices.READY_FOR_PICKUP,
            OrderStatusChoices.READY_TO_SHIP,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.AWAITING_ASSEMBLY: frozenset(
        {
            OrderStatusChoices.READY_TO_SHIP,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.READY_FOR_PICKUP: frozenset(
        {
            OrderStatusChoices.COMPLETED,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.READY_TO_SHIP: frozenset(
        {
            OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.TRANSFERRED_TO_DELIVERY: frozenset(
        {
            OrderStatusChoices.COMPLETED,
            OrderStatusChoices.CANCELED,
        }
    ),
    OrderStatusChoices.COMPLETED: frozenset(),
    OrderStatusChoices.CANCELED: frozenset(),
}


@dataclass(frozen=True)
class OrderLine:
    """Позиция для размещения заказа"""

    stock_item_id: int
    quantity: int


_status_machine = StateMachine(
    ORDER_STATUS_TRANSITIONS,
    choices=OrderStatusChoices.choices,
    error_class=OrderTransitionError,
)


def can_transition(from_status: str, to_status: str) -> bool:
    """Проверяет допустимость перехода статуса заказа"""

    return _status_machine.can_transition(from_status, to_status)


def _accrue_pickup_charge_on_work_completion(order: Order, to_status: str, user) -> None:
    """Начисляет вознаграждение после завершения работы ПВЗ с заказом"""

    pickup_work_completed = order.network_pickup_point_id and (
        (
            to_status == OrderStatusChoices.COMPLETED
            and order.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT
        )
        or (
            to_status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY
            and order.delivery_method in CARRIER_DELIVERY_METHODS
        )
    )
    if not pickup_work_completed:
        return

    from pickup.services import accrue_pickup_service_charges

    accrue_pickup_service_charges(
        order=order,
        pickup_point=order.network_pickup_point,
        created_by=user,
    )


def _validate_shipping_transition(order, to_status):
    """Проверяет упаковку перед отправкой и необходимость сверки при отмене"""
    if to_status == OrderStatusChoices.CANCELED and order.carrier_request_started_at:
        raise OrderTransitionError('Сначала сверьте и отмените отправление у перевозчика')

    if (
        to_status == OrderStatusChoices.READY_TO_SHIP
        and order.delivery_method in CARRIER_DELIVERY_METHODS
        and order.network_pickup_point_id
        and not order.cargo_places.exists()
    ):
        raise OrderTransitionError('Укажите хотя бы одно грузовое место перед отправкой заказа')


@transaction.atomic
def change_order_status(order: Order, to_status: str, *, user=None, comment: str = '', occurred_at=None) -> Order:
    """Меняет статус заказа по таблице переходов и применяет side-effects перехода"""

    Order.objects.select_for_update().get(pk=order.pk)
    order.refresh_from_db()
    from_status = order.status
    if from_status == to_status:
        return order

    _status_machine.validate(from_status, to_status)
    _validate_shipping_transition(order, to_status)

    update_fields = ['status', 'updated_at']
    order.status = to_status
    now = occurred_at or timezone.now()

    if to_status == OrderStatusChoices.CONFIRMED and not order.confirmed_at:
        order.confirmed_at = now
        update_fields.append('confirmed_at')

    if to_status in {OrderStatusChoices.READY_FOR_PICKUP, OrderStatusChoices.READY_TO_SHIP} and not order.ready_at:
        order.ready_at = now
        update_fields.append('ready_at')

    if to_status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY and not order.transferred_to_delivery_at:
        order.transferred_to_delivery_at = now
        update_fields.append('transferred_to_delivery_at')

    if to_status == OrderStatusChoices.COMPLETED and not order.completed_at:
        order.completed_at = now
        update_fields.append('completed_at')

    if to_status == OrderStatusChoices.CANCELED:
        order.canceled_at = now
        update_fields.append('canceled_at')
        _release_order_reservations(order)
        _cancel_open_order_items(order, reason=comment or 'Заказ отменён')

    order.save(update_fields=update_fields)
    logger.info(
        'Order %s status changed: %s -> %s',
        order.number,
        from_status,
        to_status,
        extra={'order_id': order.pk, 'user_id': getattr(user, 'pk', None), 'comment': comment},
    )

    _accrue_pickup_charge_on_work_completion(order, to_status, user)

    order_id = order.pk
    if to_status == OrderStatusChoices.CONFIRMED:
        from order.notifications import notify_customer_order_confirmed

        transaction.on_commit(lambda: notify_customer_order_confirmed(order_id))
    elif to_status == OrderStatusChoices.AWAITING_ASSEMBLY:
        from order.notifications import notify_order_arrived_at_pvz

        transaction.on_commit(lambda: notify_order_arrived_at_pvz(order_id))
    elif to_status == OrderStatusChoices.READY_FOR_PICKUP:
        from order.notifications import notify_ready_for_pickup, queue_ready_for_pickup_sms

        transaction.on_commit(lambda: notify_ready_for_pickup(order_id))
        transaction.on_commit(lambda: queue_ready_for_pickup_sms(order_id))
    elif to_status == OrderStatusChoices.READY_TO_SHIP:
        from order.notifications import notify_order_ready_to_ship

        transaction.on_commit(lambda: notify_order_ready_to_ship(order_id))
    elif to_status == OrderStatusChoices.TRANSFERRED_TO_DELIVERY:
        from order.notifications import notify_order_transferred_to_delivery

        transaction.on_commit(lambda: notify_order_transferred_to_delivery(order_id))
    elif to_status == OrderStatusChoices.CANCELED:
        from pickup.issue_services import close_canceled_order_sessions

        close_canceled_order_sessions(order)
        _route_units_for_canceled_order(order, user=user, reason=comment or 'Заказ отменён')
        from payment.services import refund_yookassa_payments_for_canceled_order

        refunded_amount = refund_yookassa_payments_for_canceled_order(order)
        from order.notifications import notify_seller_order_canceled, notify_customer_order_canceled

        transaction.on_commit(lambda: notify_seller_order_canceled(order_id))
        transaction.on_commit(lambda: notify_customer_order_canceled(order_id, refunded_amount=refunded_amount))

    return order


@transaction.atomic
def complete_carrier_delivery(order: Order, *, user, completed_at=None) -> Order:
    """Завершает доставку после подтверждения получения заказа клиентом"""

    from fulfillment.models import FulfillmentUnitStatusChoices
    from fulfillment.services import set_unit_status

    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.delivery_method not in CARRIER_DELIVERY_METHODS:
        raise OrderTransitionError('Заказ не передан транспортной компании')
    if order.status != OrderStatusChoices.TRANSFERRED_TO_DELIVERY:
        raise OrderTransitionError('Завершить можно только заказ в статусе «Передан в доставку»')

    units = list(order.fulfillment_units.select_for_update(of=('self',)).select_related('order_item'))
    if not units or any(unit.status != FulfillmentUnitStatusChoices.IN_DELIVERY for unit in units):
        raise OrderTransitionError('Не все единицы заказа находятся в доставке')

    for unit in units:
        set_unit_status(
            unit=unit,
            status=FulfillmentUnitStatusChoices.ISSUED,
            user=user,
            comment='Получено клиентом у перевозчика',
            occurred_at=completed_at,
        )
    return change_order_status(
        order,
        OrderStatusChoices.COMPLETED,
        user=user,
        comment='Получено у перевозчика',
        occurred_at=completed_at,
    )


@transaction.atomic
def complete_order_packing(order: Order, cargo_places: list[dict], *, user=None) -> Order:
    """Сохраняет упаковку и только затем переводит заказ в ожидание отправки"""

    if not cargo_places:
        raise ValidationError({'cargo_places': 'Укажите хотя бы одно грузовое место'})
    if len(cargo_places) > 20:
        raise ValidationError({'cargo_places': 'В заказе может быть не больше 20 грузовых мест'})

    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    locked_order.cargo_places.all().delete()
    places = [
        OrderCargoPlace(order=locked_order, number=number, **place)
        for number, place in enumerate(cargo_places, start=1)
    ]
    for place in places:
        place.full_clean()
    OrderCargoPlace.objects.bulk_create(places)
    return change_order_status(
        locked_order,
        OrderStatusChoices.READY_TO_SHIP,
        user=user,
        comment='Заказ собран и упакован',
    )


def cancel_order(order: Order, *, user=None, reason: str = '') -> Order:
    """Отменяет заказ с освобождением резервов"""

    return change_order_status(order, OrderStatusChoices.CANCELED, user=user, comment=reason)


@transaction.atomic
def hard_delete_orders(order_ids) -> int:
    """Полностью удаляет заказы и связанные операционные данные"""

    order_ids = list(Order.objects.select_for_update().filter(pk__in=order_ids).values_list('pk', flat=True))
    if not order_ids:
        return 0

    item_ids = list(OrderItem.objects.filter(order_id__in=order_ids).values_list('pk', flat=True))

    from chat.models import ChatRoom
    from pickup.models import PickupIssueSession, PickupServiceCharge
    from finance.models import CashFlow, FinanceOperation, EmployeeLedgerEntry, SupplierLedgerEntry
    from payment.models import OrderPayment, PaymentRefund
    from fulfillment.models import SupplierReturn, FulfillmentUnit, FulfillmentEvent
    from suppliers.common.models import SupplierOrder, SupplierOrderItem

    unit_ids = list(FulfillmentUnit.objects.filter(order_id__in=order_ids).values_list('pk', flat=True))
    payment_ids = list(OrderPayment.objects.filter(order_id__in=order_ids).values_list('pk', flat=True))
    if PaymentRefund.objects.filter(payment_id__in=payment_ids, status__in=('pending', 'review')).exists():
        raise OrderHardDeleteError('Нельзя удалить заказ с незавершённым возвратом платежа')
    charge_ids = list(PickupServiceCharge.objects.filter(order_id__in=order_ids).values_list('pk', flat=True))
    supplier_order_ids = list(SupplierOrder.objects.filter(order_id__in=order_ids).values_list('pk', flat=True))
    supplier_return_ids = _supplier_return_ids_for_hard_delete(unit_ids)

    finance_operation_ids = set(
        FinanceOperation.objects.filter(
            Q(order_id__in=order_ids)
            | Q(payment_id__in=payment_ids)
            | Q(pickup_charge_id__in=charge_ids)
            | Q(supplier_order_id__in=supplier_order_ids)
        ).values_list('pk', flat=True)
    )
    finance_operation_ids.update(
        EmployeeLedgerEntry.objects.filter(order_id__in=order_ids).values_list('operation_id', flat=True)
    )
    finance_operation_ids.update(
        SupplierLedgerEntry.objects.filter(supplier_order_id__in=supplier_order_ids).values_list(
            'operation_id', flat=True
        )
    )

    _restore_stock_for_hard_delete(order_ids)

    CashFlow.objects.filter(operation_id__in=finance_operation_ids).delete()
    EmployeeLedgerEntry.objects.filter(Q(operation_id__in=finance_operation_ids) | Q(order_id__in=order_ids)).delete()
    SupplierLedgerEntry.objects.filter(
        Q(operation_id__in=finance_operation_ids) | Q(supplier_order_id__in=supplier_order_ids)
    ).delete()
    PaymentRefund.objects.filter(payment_id__in=payment_ids).delete()
    FinanceOperation.objects.filter(pk__in=finance_operation_ids).delete()

    PickupIssueSession.objects.filter(order_id__in=order_ids).delete()
    SupplierReturn.objects.filter(pk__in=supplier_return_ids).delete()
    FulfillmentEvent.objects.filter(unit_id__in=unit_ids).delete()
    FulfillmentUnit.objects.filter(pk__in=unit_ids).delete()
    SupplierOrderItem.objects.filter(
        Q(supplier_order_id__in=supplier_order_ids) | Q(order_item_id__in=item_ids)
    ).delete()
    SupplierOrder.objects.filter(pk__in=supplier_order_ids).delete()
    PickupServiceCharge.objects.filter(pk__in=charge_ids).delete()
    OrderPayment.objects.filter(pk__in=payment_ids).delete()
    ChatRoom.objects.filter(order_id__in=order_ids).delete()
    OrderItem.objects.filter(pk__in=item_ids).delete()
    Order.objects.filter(pk__in=order_ids).delete()
    return len(order_ids)


def _supplier_return_ids_for_hard_delete(unit_ids: list[int]) -> list[int]:
    from fulfillment.models import SupplierReturn

    if not unit_ids:
        return []

    selected_unit_ids = set(unit_ids)
    supplier_return_ids: list[int] = []
    blocking_numbers: list[str] = []
    supplier_returns = SupplierReturn.objects.filter(units__in=unit_ids).distinct().prefetch_related('units')
    for supplier_return in supplier_returns:
        return_unit_ids = set(supplier_return.units.values_list('pk', flat=True))
        if return_unit_ids <= selected_unit_ids:
            supplier_return_ids.append(supplier_return.pk)
        else:
            blocking_numbers.append(str(supplier_return.pk))

    if blocking_numbers:
        raise OrderHardDeleteError(
            'Нельзя удалить заказы: возвраты поставщикам содержат товары из других заказов. '
            f'Сначала выберите все заказы из актов: {", ".join(blocking_numbers)}'
        )

    return supplier_return_ids


def _restore_stock_for_hard_delete(order_ids: list[int]) -> None:
    from catalog.services import lock_stock_row
    from fulfillment.models import FulfillmentUnitStatusChoices

    items = OrderItem.objects.filter(order_id__in=order_ids).select_related('product', 'warehouse').order_by('pk')
    for item in items:
        stock = lock_stock_row(product_id=item.product_id, warehouse_id=item.warehouse_id)
        if stock is None:
            continue

        update_fields = ['updated_at']
        if item.reserved_quantity:
            stock.reserved_qty = max(stock.reserved_qty - item.reserved_quantity, 0)
            update_fields.append('reserved_qty')

        moved_count = item.fulfillment_units.exclude(status=FulfillmentUnitStatusChoices.CREATED).count()
        if moved_count and stock.qty is not None:
            stock.qty += moved_count
            update_fields.append('qty')

        if len(update_fields) > 1:
            stock.save(update_fields=[*dict.fromkeys(update_fields)])


def _prepare_order_destination(order, recipient_name, recipient_phone):
    """Проверяет получателя и сохраняет выбранное место получения и условия резерва"""
    customer = order.customer
    from phonenumbers import NumberParseException
    from phonenumber_field.phonenumber import PhoneNumber

    name = (recipient_name if recipient_name is not None else customer.get_full_name()).strip()
    try:
        phone = PhoneNumber.from_string(str(recipient_phone if recipient_phone is not None else customer.phone or ''))
    except NumberParseException as error:
        raise ValidationError({'recipient': 'Укажите корректный телефон получателя'}) from error
    if not name or not phone.is_valid():
        raise ValidationError({'recipient': 'Укажите имя и корректный телефон получателя'})

    order.recipient_name = name
    order.recipient_phone = phone.as_e164
    if order.carrier_pickup_point_id:
        order.delivery_destination_snapshot = {
            'carrier_code': order.carrier_pickup_point.carrier_code,
            'external_code': order.carrier_pickup_point.external_code,
            'name': order.carrier_pickup_point.name,
            'address': order.carrier_pickup_point.address,
        }
    elif order.delivery_address:
        order.delivery_destination_snapshot = {'address': order.delivery_address}
    order.delivery_quote_confirmed = order.delivery_method in (
        DeliveryTypeChoices.PICKUP_POINT,
        DeliveryTypeChoices.NETWORK_PICKUP_POINT,
    ) or (order.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY and bool(order.carrier_pickup_point_id))
    if order.requires_online_payment:
        from datetime import timedelta

        from django.conf import settings

        order.reservation_expires_at = timezone.now() + timedelta(minutes=settings.ORDER_RESERVATION_MINUTES)


@transaction.atomic
def place_order(
    *,
    customer,
    city,
    delivery_method: str,
    lines: list[OrderLine],
    store=None,
    network_pickup_point=None,
    transport_company_code: str | None = None,
    delivery_address: str | None = None,
    comment: str | None = None,
    carrier_pickup_point=None,
    recipient_name: str | None = None,
    recipient_phone: str | None = None,
    requires_online_payment: bool = False,
    expected_prices: dict[int, int] | None = None,
) -> Order:
    """Создаёт заказ выбранного продавца с резервами и снимками цен в одной транзакции"""

    if not lines:
        raise ValidationError({'items': 'Нельзя оформить заказ без позиций'})

    quantities: dict[int, int] = {}
    for line in lines:
        if line.quantity < 1:
            raise ValidationError({'items': 'Количество в позиции должно быть больше нуля'})
        quantities[line.stock_item_id] = quantities.get(line.stock_item_id, 0) + line.quantity

    stocks = lock_stock_rows(sorted(quantities))
    missing_ids = set(quantities) - set(stocks)
    if missing_ids:
        raise ValidationError({'items': 'Часть остатков не найдена или недоступна'})

    for stock in stocks.values():
        if not (
            stock.is_active and stock.product.is_active and stock.product.seller.is_active and stock.warehouse.is_active
        ):
            raise ValidationError({'items': f'Товар «{stock.product}» недоступен для заказа'})

    seller_ids = {stock.product.seller_id for stock in stocks.values()}
    if len(seller_ids) > 1:
        raise ValidationError({'items': 'Все позиции заказа должны принадлежать одному продавцу'})
    seller = next(iter(stocks.values())).product.seller

    if expected_prices is not None and any(expected_prices.get(pk) != stock.price for pk, stock in stocks.items()):
        raise ValidationError({'expected_prices': 'Цены изменились. Обновите корзину и подтвердите стоимость'})

    # Резервируем в стабильном порядке id
    for stock_id in sorted(quantities):
        reserve_stock(stocks[stock_id], quantities[stock_id])

    order = Order(
        customer=customer,
        city=city,
        seller=seller,
        delivery_method=delivery_method,
        store=store,
        network_pickup_point=network_pickup_point,
        transport_company_code=transport_company_code or None,
        delivery_address=delivery_address or None,
        comment=comment or None,
        carrier_pickup_point=carrier_pickup_point,
        requires_online_payment=requires_online_payment and seller.yookassa_available,
    )
    _prepare_order_destination(order, recipient_name, recipient_phone)
    from .pricing import apply_seller_service_prices

    apply_seller_service_prices(order)
    order.full_clean()
    from .receiving import validate_pickup_destination

    validate_pickup_destination(
        list(stocks.values()),
        city=city,
        delivery_method=delivery_method,
        store=store,
        network_pickup_point=network_pickup_point,
    )
    order.save()

    for stock_id in sorted(quantities):
        stock = stocks[stock_id]
        quantity = quantities[stock_id]
        item = OrderItem(
            order=order,
            seller=seller,
            product=stock.product,
            warehouse=stock.warehouse,
            quantity=quantity,
            reserved_quantity=quantity,
            retail_price_snapshot=stock.price,
            wholesale_price_snapshot=stock.wholesale_price or 0,
        )
        item.full_clean()
        item.save()

    order.recalculate_totals()
    order.save(update_fields=['subtotal_snapshot', 'total_snapshot', 'updated_at'])

    from fulfillment.services import ensure_units_for_order

    ensure_units_for_order(order)

    from order.delivery import estimate_delivery

    order.delivery_estimate_snapshot = estimate_delivery(
        list(stocks.values()),
        city=city,
        delivery_method=delivery_method,
        store=store,
        network_pickup_point=network_pickup_point,
        carrier_code=transport_company_code,
    )
    order.save(update_fields=['delivery_estimate_snapshot', 'updated_at'])

    from chat.services import ensure_order_room

    ensure_order_room(order=order)
    order_id = order.pk

    # Покупателю — подтверждение оформления (WebPush + email)
    from order.notifications import notify_customer_order_created, notify_telegram_order_created

    transaction.on_commit(lambda: notify_customer_order_created(order_id))
    transaction.on_commit(lambda: notify_telegram_order_created(order_id))

    # WebPush менеджерам ПВЗ если заказ идёт в сетевой ПВЗ
    if order.network_pickup_point_id:
        from order.notifications import notify_pvz_managers_new_order

        transaction.on_commit(lambda: notify_pvz_managers_new_order(order_id))

    return order


@transaction.atomic
def reject_order_item(item: OrderItem, *, reason: str = '', user=None) -> OrderItem:
    """Отклоняет позицию заказа и освобождает её резерв"""

    if item.status in {OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED}:
        return item

    _release_item_reservation(item)
    item.status = OrderItemStatusChoices.REJECTED
    item.reject_reason = (reason or 'Позиция отклонена')[:255]
    item.save(update_fields=['status', 'reject_reason', 'reserved_quantity', 'updated_at'])

    item.order.recalculate_totals()
    item.order.save(update_fields=['subtotal_snapshot', 'total_snapshot', 'updated_at'])

    logger.info(
        'Order item %s rejected',
        item.pk,
        extra={'order_id': item.order_id, 'user_id': getattr(user, 'pk', None), 'reason': reason},
    )

    return item


@transaction.atomic
def sync_order_after_items_change(order: Order, *, reserve_new: bool = True) -> None:
    """Приводит заказ в консистентное состояние после ручного изменения позиций.

    Пересчитывает итоги, досоздаёт единицы выполнения и выравнивает резервы:
    желаемый резерв позиции = количество её единиц в статусе `created`
    (ещё не покинувших склад).
    """

    from fulfillment.models import FulfillmentUnitStatusChoices
    from fulfillment.services import ensure_units_for_order

    order.recalculate_totals()
    order.save(update_fields=['subtotal_snapshot', 'total_snapshot', 'updated_at'])

    ensure_units_for_order(order)

    for item in order.items.select_related('product', 'warehouse'):
        if item.status in {OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED}:
            desired_reserved = 0
        else:
            desired_reserved = item.fulfillment_units.filter(status=FulfillmentUnitStatusChoices.CREATED).count()

        delta = desired_reserved - item.reserved_quantity
        if delta == 0:
            continue

        stock = lock_stock_row(product_id=item.product_id, warehouse_id=item.warehouse_id)
        if stock is None:
            logger.warning(
                'No stock row for order item %s (product=%s, warehouse=%s), reservation skipped',
                item.pk,
                item.product_id,
                item.warehouse_id,
            )
            item.reserved_quantity = desired_reserved
            item.save(update_fields=['reserved_quantity', 'updated_at'])
            continue

        if delta > 0:
            if reserve_new:
                reserve_stock(stock, delta)  # может бросить InsufficientStockError
        else:
            release_stock(stock, -delta)

        item.reserved_quantity = desired_reserved
        item.save(update_fields=['reserved_quantity', 'updated_at'])


@transaction.atomic
def commit_order_item_unit(item: OrderItem) -> None:
    """Списывает резерв и остаток за одну физическую единицу позиции.

    Вызывается, когда `FulfillmentUnit` впервые покидает статус `created`
    (товар физически покинул склад).
    """

    stock = lock_stock_row(product_id=item.product_id, warehouse_id=item.warehouse_id)
    if stock is not None:
        commit_stock(stock, 1)

    if item.reserved_quantity > 0:
        item.reserved_quantity -= 1
        item.save(update_fields=['reserved_quantity', 'updated_at'])


def _release_item_reservation(item: OrderItem) -> None:
    """Освобождает остаток резерва позиции (строка остатка блокируется внутри)"""

    if item.reserved_quantity < 1:
        return

    stock = lock_stock_row(product_id=item.product_id, warehouse_id=item.warehouse_id)
    if stock is not None:
        release_stock(stock, item.reserved_quantity)

    item.reserved_quantity = 0


def _release_order_reservations(order: Order) -> None:
    """Освобождает резервы всех позиций заказа"""

    for item in order.items.select_related('product', 'warehouse'):
        if item.reserved_quantity < 1:
            continue
        _release_item_reservation(item)
        item.save(update_fields=['reserved_quantity', 'updated_at'])


def _cancel_open_order_items(order: Order, *, reason: str) -> None:
    """Переводит незавершённые позиции отменённого заказа в статус «Отменен»"""

    open_items = order.items.exclude(
        status__in=[OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED],
    )
    open_items.update(status=OrderItemStatusChoices.CANCELED, reject_reason=reason[:255], updated_at=timezone.now())


def _route_units_for_canceled_order(order: Order, *, user, reason: str) -> None:
    """Аннулирует неотправленные единицы и оформляет возврат уже прибывших"""

    from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
    from fulfillment.services import set_unit_status

    units = FulfillmentUnit.objects.filter(
        order=order,
        status__in=(
            FulfillmentUnitStatusChoices.DELIVERED,
            FulfillmentUnitStatusChoices.IN_DELIVERY,
        ),
    ).select_related('order', 'order_item')
    for unit in units:
        statuses = {
            FulfillmentUnitStatusChoices.DELIVERED: FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.IN_DELIVERY: FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER,
        }
        set_unit_status(
            unit=unit,
            status=statuses[unit.status],
            user=user,
            comment=reason,
        )
