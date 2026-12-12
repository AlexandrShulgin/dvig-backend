"""Проверенная смена пункта получения группы заказов"""

from django.db import transaction
from django.core.exceptions import ValidationError

from pickup.models import PickupPoint
from seller.models import WarehouseDeliverySchedule
from fulfillment.models import FulfillmentUnitStatusChoices
from transport_companies.common.models import CarrierPickupPoint

from .models import Order, OrderStatusChoices, DeliveryTypeChoices, OrderItemStatusChoices
from .delivery import estimate_delivery
from .receiving import validate_carrier_destination


def _check_orders(orders, order_ids):
    """Отклоняет чужие, подтверждённые и уже обрабатываемые заказы всей группы"""
    if not order_ids or len(orders) != len(set(order_ids)):
        raise ValidationError('Заказы не найдены')
    for order in orders:
        if order.status != OrderStatusChoices.NEW:
            raise ValidationError('ПВЗ можно менять только до подтверждения заказа')
        if order.carrier_request_started_at or order.payments.exclude(status='canceled').exists():
            raise ValidationError('Нельзя менять ПВЗ после начала оплаты или отправки')
        if order.fulfillment_units.exclude(status=FulfillmentUnitStatusChoices.CREATED).exists():
            raise ValidationError('Товары заказа уже в обработке')


def _check_destination(order, point, *, carrier):
    """Проверяет доступность маршрута для каждой действующей позиции заказа"""
    expected_method = DeliveryTypeChoices.TRANSPORT_COMPANY if carrier else DeliveryTypeChoices.NETWORK_PICKUP_POINT
    if order.delivery_method != expected_method:
        raise ValidationError('Новая точка должна соответствовать способу доставки заказа')
    if carrier:
        validate_carrier_destination(point, city=point.city, carrier_code=order.transport_company_code)
    items = list(
        order.items.exclude(
            status__in=(OrderItemStatusChoices.CANCELED, OrderItemStatusChoices.REJECTED)
        ).select_related('warehouse__seller_branch__city__region')
    )
    if not items or any(not item.warehouse.is_active for item in items):
        raise ValidationError('Нет доступных позиций для доставки')
    if not carrier:
        warehouses = {item.warehouse_id for item in items}
        reachable = set(
            WarehouseDeliverySchedule.objects.filter(
                pickup_point=point,
                warehouse_id__in=warehouses,
                is_active=True,
            ).values_list('warehouse_id', flat=True)
        )
        if warehouses != reachable:
            raise ValidationError('В выбранный ПВЗ нельзя доставить все позиции заказов')
    return estimate_delivery(
        items,
        city=point.city,
        delivery_method=order.delivery_method,
        network_pickup_point=order.network_pickup_point if carrier else point,
        carrier_code=order.transport_company_code,
    )


@transaction.atomic
def change_pickup_point(*, customer, order_ids, network_pickup_point_id=None, carrier_pickup_point_id=None):
    """Меняет ПВЗ всей группы или откатывает её целиком при недоступности хотя бы одного заказа"""
    if bool(network_pickup_point_id) == bool(carrier_pickup_point_id):
        raise ValidationError('Выберите ровно один сетевой ПВЗ или ПВЗ перевозчика')
    orders = list(Order.objects.select_for_update().filter(customer=customer, pk__in=order_ids).order_by('pk'))
    _check_orders(orders, order_ids)
    carrier = carrier_pickup_point_id is not None
    model = CarrierPickupPoint if carrier else PickupPoint
    filters = {'is_handout': True, 'location__isnull': False} if carrier else {}
    point = (
        model.objects.filter(
            pk=carrier_pickup_point_id if carrier else network_pickup_point_id, is_active=True, **filters
        )
        .select_related('city__region')
        .first()
    )
    if point is None:
        raise ValidationError('ПВЗ недоступен')
    for order in orders:
        quote_confirmed = order.delivery_quote_confirmed
        estimate = _check_destination(order, point, carrier=carrier)
        order.city = point.city
        if carrier:
            order.carrier_pickup_point = point
            order.delivery_address = None
        else:
            if order.network_pickup_point_id != point.pk:
                order.pickup_price_snapshot = point.pickup_price
            order.network_pickup_point = point
        order.full_clean()
        order.delivery_estimate_snapshot = estimate
        order.delivery_quote_confirmed = False
        # Перевозчик сохраняется, поэтому уже согласованные фиксированные услуги не меняются
        order.save()
        Order.objects.filter(pk=order.pk).update(delivery_quote_confirmed=quote_confirmed)
        order.delivery_quote_confirmed = quote_confirmed
        if not carrier:
            order.fulfillment_units.update(network_pickup_point=point)
    return orders
