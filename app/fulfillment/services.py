import logging

from datetime import datetime
from collections import Counter
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from django.db.models import Q
from django.core.exceptions import ValidationError, PermissionDenied

from order.models import Order, OrderItem, OrderStatusChoices, CARRIER_DELIVERY_METHODS
from fulfillment.models import (
    SupplierReturn,
    FulfillmentUnit,
    FulfillmentEvent,
    FulfillmentEventTypeChoices,
    SupplierReturnStatusChoices,
    FulfillmentUnitStatusChoices,
    FULFILLMENT_UNIT_OPEN_STATUSES,
    FulfillmentReturnReasonTypeChoices,
    FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES,
)
from pickup.permissions import (
    PickupPointPermission,
    get_user_pickup_points,
    has_pickup_point_permission,
    require_pickup_point_permission,
)
from common.state_machine import StateMachine


logger = logging.getLogger(__name__)


class FulfillmentTransitionError(ValidationError):
    """Недопустимый переход статуса единицы выполнения"""


#: Явная таблица допустимых переходов статуса единицы выполнения.
#: Любой переход, которого нет в таблице, запрещён. Терминальные статусы
#: (DAMAGED, RETURNED, RETURN_REJECTED, CANCELED, LOST) имеют пустое множество.
FULFILLMENT_UNIT_TRANSITIONS: dict[str, frozenset[str]] = {
    FulfillmentUnitStatusChoices.CREATED: frozenset(
        {
            FulfillmentUnitStatusChoices.IN_TRANSIT,
            FulfillmentUnitStatusChoices.DELIVERED,
            FulfillmentUnitStatusChoices.DAMAGED,
            FulfillmentUnitStatusChoices.ISSUED,
            FulfillmentUnitStatusChoices.IN_DELIVERY,
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT,
        }
    ),
    FulfillmentUnitStatusChoices.IN_TRANSIT: frozenset(
        {
            FulfillmentUnitStatusChoices.DELIVERED,
            FulfillmentUnitStatusChoices.DAMAGED,
            FulfillmentUnitStatusChoices.ISSUED,
            FulfillmentUnitStatusChoices.IN_DELIVERY,
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT,
        }
    ),
    FulfillmentUnitStatusChoices.DELIVERED: frozenset(
        {
            FulfillmentUnitStatusChoices.ISSUED,
            FulfillmentUnitStatusChoices.IN_DELIVERY,
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURN_REQUESTED,
            FulfillmentUnitStatusChoices.DAMAGED,
        }
    ),
    FulfillmentUnitStatusChoices.RETURN_REQUESTED: frozenset(
        {
            FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
            FulfillmentUnitStatusChoices.RETURN_WAIVED,
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURN_REJECTED,
            FulfillmentUnitStatusChoices.CANCELED,
            FulfillmentUnitStatusChoices.LOST,
        }
    ),
    FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT: frozenset(
        {
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURN_WAIVED,
            FulfillmentUnitStatusChoices.LOST,
        }
    ),
    FulfillmentUnitStatusChoices.RETURN_WAIVED: frozenset(),
    FulfillmentUnitStatusChoices.RETURN_PENDING: frozenset(
        {
            FulfillmentUnitStatusChoices.RETURNED,
            FulfillmentUnitStatusChoices.CANCELED,
            FulfillmentUnitStatusChoices.LOST,
        }
    ),
    FulfillmentUnitStatusChoices.ISSUED: frozenset({FulfillmentUnitStatusChoices.RETURN_REQUESTED}),
    FulfillmentUnitStatusChoices.IN_DELIVERY: frozenset(
        {FulfillmentUnitStatusChoices.ISSUED, FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER}
    ),
    FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER: frozenset({FulfillmentUnitStatusChoices.RETURN_PENDING}),
    FulfillmentUnitStatusChoices.DAMAGED: frozenset(),
    FulfillmentUnitStatusChoices.RETURNED: frozenset(),
    FulfillmentUnitStatusChoices.RETURN_REJECTED: frozenset(),
    FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT: frozenset({FulfillmentUnitStatusChoices.RETURN_PENDING}),
    FulfillmentUnitStatusChoices.CANCELED: frozenset(),
    FulfillmentUnitStatusChoices.LOST: frozenset(),
}


_unit_machine = StateMachine(
    FULFILLMENT_UNIT_TRANSITIONS,
    choices=FulfillmentUnitStatusChoices.choices,
    error_class=FulfillmentTransitionError,
)

#: Терминальные статусы единицы выполнения, выведенные из таблицы переходов
#: (статусы с пустым множеством исходящих переходов).
FULFILLMENT_UNIT_FINAL_STATUSES = _unit_machine.final_statuses()


def can_transition_unit(from_status: str, to_status: str) -> bool:
    """Проверяет допустимость перехода статуса единицы выполнения"""

    return _unit_machine.can_transition(from_status, to_status)


def can_apply_unit_action(user, unit: FulfillmentUnit, action: str) -> bool:
    """Проверяет, можно ли применить действие к единице текущим пользователем"""

    action_config = FULFILLMENT_ACTIONS.get(action)
    if not action_config:
        return False
    if unit.status not in action_config['allowed_statuses']:
        return False
    if not can_transition_unit(unit.status, action_config['target_status']):
        return False
    if action_config.get('superuser_required') and not user.is_superuser:
        return False

    return can_access_unit(user, unit, action_config['permission'])


def get_available_unit_actions(user, unit: FulfillmentUnit) -> list[str]:
    """Возвращает доступные пользователю действия для единицы"""

    return [action for action in FULFILLMENT_ACTIONS if can_apply_unit_action(user, unit, action)]


def issue_resolved_statuses(*, is_transport_company: bool) -> frozenset[str]:
    """Статусы единиц, по которым выдача «закрыта» и заказ можно завершать.

    Для доставки транспортной компанией единица закрывается переходом в
    IN_DELIVERY, поэтому он добавляется к базовому набору.
    """

    if is_transport_company:
        return FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES | {FulfillmentUnitStatusChoices.IN_DELIVERY}
    return FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES


@dataclass(frozen=True)
class FulfillmentOrderLookupResult:
    """Результат поиска заказа в рабочем месте выполнения"""

    own_orders: list[Order]
    other_point_orders: list[Order]


FULFILLMENT_ACTIONS = {
    'delivered': {
        'label': 'Доставлено',
        'target_status': FulfillmentUnitStatusChoices.DELIVERED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT},
        'permission': PickupPointPermission.ORDERS_RECEIVE,
        'default_comment': 'Товар принят в ПВЗ',
    },
    'damaged': {
        'label': 'Отменено / брак',
        'target_status': FulfillmentUnitStatusChoices.DAMAGED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.CREATED, FulfillmentUnitStatusChoices.IN_TRANSIT},
        'permission': PickupPointPermission.ORDERS_RECEIVE,
        'default_comment': 'Товар отменен при приемке',
    },
    'issued': {
        'label': 'Выдать',
        'target_status': FulfillmentUnitStatusChoices.ISSUED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.DELIVERED},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Товар выдан клиенту',
    },
    'return_pending': {
        'label': 'Клиент отказался',
        'target_status': FulfillmentUnitStatusChoices.RETURN_PENDING,
        'allowed_statuses': {
            FulfillmentUnitStatusChoices.DELIVERED,
            FulfillmentUnitStatusChoices.RETURN_REQUESTED,
            FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
            FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER,
        },
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Клиент отказался от товара',
    },
    'return_requested': {
        'label': 'Запрошен возврат',
        'target_status': FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.ISSUED},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Клиент запросил возврат товара',
        'superuser_required': True,
    },
    'returned': {
        'label': 'Вернуть поставщику',
        'target_status': FulfillmentUnitStatusChoices.RETURNED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.RETURN_PENDING},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Товар возвращен поставщику',
    },
    'return_rejected': {
        'label': 'Отказать в возврате',
        'target_status': FulfillmentUnitStatusChoices.RETURN_REJECTED,
        'allowed_statuses': {FulfillmentUnitStatusChoices.RETURN_REQUESTED},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Отказано в возврате товара',
        'comment_required': True,
    },
    'canceled': {
        'label': 'Аннулировать',
        'target_status': FulfillmentUnitStatusChoices.CANCELED,
        'allowed_statuses': {
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        },
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Возврат аннулирован',
        'superuser_required': True,
    },
    'lost': {
        'label': 'Утерян',
        'target_status': FulfillmentUnitStatusChoices.LOST,
        'allowed_statuses': {
            FulfillmentUnitStatusChoices.RETURN_PENDING,
            FulfillmentUnitStatusChoices.RETURN_REQUESTED,
            FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
        },
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Товар потерян',
        'superuser_required': True,
    },
    'in_delivery': {
        'label': 'Передать в доставку',
        'target_status': FulfillmentUnitStatusChoices.IN_DELIVERY,
        'allowed_statuses': {FulfillmentUnitStatusChoices.DELIVERED},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Товар передан в доставку',
    },
    'returning_from_carrier': {
        'label': 'Невыкуп ТК',
        'target_status': FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER,
        'allowed_statuses': {FulfillmentUnitStatusChoices.IN_DELIVERY},
        'permission': PickupPointPermission.ORDERS_ISSUE,
        'default_comment': 'Клиент не забрал отправление у перевозчика',
    },
}


STATUS_VARIANTS = {
    FulfillmentUnitStatusChoices.CREATED: 'info',
    FulfillmentUnitStatusChoices.IN_TRANSIT: 'info',
    FulfillmentUnitStatusChoices.DELIVERED: 'primary',
    FulfillmentUnitStatusChoices.DAMAGED: 'danger',
    FulfillmentUnitStatusChoices.ISSUED: 'success',
    FulfillmentUnitStatusChoices.RETURN_PENDING: 'warning',
    FulfillmentUnitStatusChoices.RETURN_REQUESTED: 'warning',
    FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT: 'warning',
    FulfillmentUnitStatusChoices.RETURN_WAIVED: 'success',
    FulfillmentUnitStatusChoices.IN_DELIVERY: 'primary',
    FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER: 'warning',
    FulfillmentUnitStatusChoices.RETURNED: 'success',
    FulfillmentUnitStatusChoices.RETURN_REJECTED: 'danger',
    FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT: 'danger',
    FulfillmentUnitStatusChoices.CANCELED: 'danger',
    FulfillmentUnitStatusChoices.LOST: 'danger',
}


def ensure_units_for_order_item(order_item: OrderItem) -> list[FulfillmentUnit]:
    """Синхронизирует физические единицы позиции заказа с её quantity.

    - Удаляет лишние единицы в статусе CREATED (quantity уменьшилось).
    - Создаёт недостающие единицы (quantity увеличилось или первичное создание).
    Единицы в других статусах (IN_TRANSIT, DELIVERED и т.д.) не трогаются.
    """

    existing = list(order_item.fulfillment_units.all())

    # Удаляем лишние единицы с unit_number > quantity только если они ещё CREATED
    surplus_ids = [
        u.pk
        for u in existing
        if u.unit_number > order_item.quantity and u.status == FulfillmentUnitStatusChoices.CREATED
    ]
    if surplus_ids:
        FulfillmentUnit.objects.filter(pk__in=surplus_ids).delete()
        existing = [u for u in existing if u.pk not in surplus_ids]

    existing_numbers = {u.unit_number for u in existing}
    units_to_create = []
    for unit_number in range(1, order_item.quantity + 1):
        if unit_number in existing_numbers:
            continue
        unit = FulfillmentUnit(order_item=order_item, unit_number=unit_number)
        unit._fill_from_order_item()
        units_to_create.append(unit)

    if units_to_create:
        FulfillmentUnit.objects.bulk_create(units_to_create)

    return list(order_item.fulfillment_units.all())


def ensure_units_for_order(order: Order) -> list[FulfillmentUnit]:
    """Создает недостающие физические единицы для всех позиций заказа и возвращает все единицы"""

    all_units: list[FulfillmentUnit] = []
    for order_item in OrderItem.objects.filter(order=order).select_related(
        'order',
        'seller',
        'product',
        'warehouse',
    ):
        all_units.extend(ensure_units_for_order_item(order_item))

    return all_units


def get_accessible_network_pickup_points(user):
    """Возвращает доступные пользователю сетевые ПВЗ"""

    return get_user_pickup_points(user)


def _build_order_lookup_query(query: str) -> Q:
    value = query.strip()
    normalized_digits = ''.join(char for char in value if char.isdigit())

    lookup = (
        Q(customer__username__icontains=value)
        | Q(customer__first_name__icontains=value)
        | Q(customer__last_name__icontains=value)
        | Q(customer__middle_name__icontains=value)
        | Q(customer__email__icontains=value)
        | Q(customer__phone__icontains=value)
    )

    if normalized_digits:
        lookup |= Q(customer__phone__icontains=normalized_digits)
        try:
            number = int(normalized_digits)
        except ValueError:
            number = None
        if number is not None:
            lookup |= Q(number=number) | Q(customer_id=number)

    return lookup


def search_network_pickup_orders(user, query: str, *, limit: int = 20) -> FulfillmentOrderLookupResult:
    """Ищет активные заказы в своих и чужих сетевых ПВЗ"""

    if not query.strip():
        return FulfillmentOrderLookupResult(own_orders=[], other_point_orders=[])

    accessible_points = get_accessible_network_pickup_points(user)
    accessible_point_ids = list(accessible_points.values_list('id', flat=True))
    base_queryset = (
        Order.objects.filter(
            _build_order_lookup_query(query),
            fulfillment_units__network_pickup_point_id__isnull=False,
            fulfillment_units__status__in=FULFILLMENT_UNIT_OPEN_STATUSES,
        )
        .select_related('customer', 'network_pickup_point')
        .distinct()
        .order_by('-created_at')
    )

    own_orders = list(base_queryset.filter(fulfillment_units__network_pickup_point_id__in=accessible_point_ids)[:limit])
    other_point_orders = []
    if user.is_superuser or accessible_point_ids:
        other_point_orders = list(
            base_queryset.exclude(fulfillment_units__network_pickup_point_id__in=accessible_point_ids)[:limit]
        )

    return FulfillmentOrderLookupResult(own_orders=own_orders, other_point_orders=other_point_orders)


def can_access_unit(user, unit: FulfillmentUnit, permission: PickupPointPermission | str) -> bool:
    """Проверяет доступ к единице выполнения с учетом способа доставки"""

    if user.is_superuser or user.has_perm('fulfillment.change_fulfillmentunit'):
        return True

    if unit.network_pickup_point_id:
        return bool(
            unit.network_pickup_point_id and has_pickup_point_permission(user, unit.network_pickup_point, permission)
        )

    return user.has_perm('order.change_order')


def require_unit_permission(user, unit: FulfillmentUnit, permission: PickupPointPermission | str) -> None:
    """Выбрасывает 403 при отсутствии доступа к единице выполнения"""

    if unit.network_pickup_point_id:
        require_pickup_point_permission(user, unit.network_pickup_point, permission)
        return

    if not can_access_unit(user, unit, permission):
        raise PermissionDenied('Недостаточно прав для выполнения заказа')


def require_order_access(
    user, order: Order, permission: PickupPointPermission | str = PickupPointPermission.ORDERS_VIEW
) -> None:
    """Проверяет доступ к рабочей карточке заказа"""

    if user.is_superuser or user.has_perm('fulfillment.view_fulfillmentunit'):
        return

    unit = (
        order.fulfillment_units.select_related('network_pickup_point')
        .filter(network_pickup_point_id__isnull=False)
        .first()
    )
    if not unit:
        if user.has_perm('order.view_order'):
            return
        raise PermissionDenied('Недостаточно прав для заказа')

    require_unit_permission(user, unit, permission)


# Статусы единиц, при которых заказ ещё ждёт товар (не все получены)
_AWAITING_STATUSES = frozenset(
    {
        FulfillmentUnitStatusChoices.CREATED,
        FulfillmentUnitStatusChoices.IN_TRANSIT,
    }
)

# Статусы, означающие что единица физически покинула склад:
# при первом переходе из `created` списываем резерв и остаток.
STOCK_COMMIT_STATUSES = frozenset(
    {
        FulfillmentUnitStatusChoices.IN_TRANSIT,
        FulfillmentUnitStatusChoices.DELIVERED,
        FulfillmentUnitStatusChoices.ISSUED,
        FulfillmentUnitStatusChoices.IN_DELIVERY,
        FulfillmentUnitStatusChoices.DAMAGED,
        FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT,
    }
)


def _apply_delivered_fields(unit: FulfillmentUnit, user, _from_status: str, _comment: str, now) -> list[str]:
    unit.received_by = user
    unit.received_at = now
    return ['received_by', 'received_at']


def _apply_damaged_fields(unit: FulfillmentUnit, user, _from_status: str, comment: str, now) -> list[str]:
    unit.received_by = user
    unit.received_at = now
    unit.problem_reason = comment or 'Брак при приемке'
    return ['received_by', 'received_at', 'problem_reason']


def _apply_issued_fields(unit: FulfillmentUnit, user, _from_status: str, _comment: str, now) -> list[str]:
    unit.issued_by = user
    unit.issued_at = now
    return ['issued_by', 'issued_at']


def _apply_returning_from_carrier_fields(
    unit: FulfillmentUnit, _user, _from_status: str, comment: str, _now
) -> list[str]:
    unit.comment = comment
    unit.return_reason_type = FulfillmentReturnReasonTypeChoices.NO_SHOW
    return ['return_reason_type', 'comment']


def _apply_return_pending_fields(unit: FulfillmentUnit, user, from_status: str, comment: str, now) -> list[str]:
    unit.comment = comment
    if from_status not in {
        FulfillmentUnitStatusChoices.RETURN_REQUESTED,
        FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
    }:
        is_no_show = (
            unit.order.status == OrderStatusChoices.CANCELED
            or from_status == FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER
        )
        unit.return_reason_type = (
            FulfillmentReturnReasonTypeChoices.NO_SHOW
            if is_no_show
            else FulfillmentReturnReasonTypeChoices.CUSTOMER_REFUSAL
        )

    if from_status == FulfillmentUnitStatusChoices.DELIVERED:
        unit.refused_by = user
        unit.refused_at = now
        unit.customer_refusal_reason = comment or 'Клиент отказался от товара'
        return ['refused_by', 'refused_at', 'customer_refusal_reason', 'return_reason_type', 'comment']

    if from_status == FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER:
        return ['return_reason_type', 'comment']

    if from_status == FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT:
        unit.received_by = user
        unit.received_at = now
        return ['received_by', 'received_at', 'return_reason_type', 'comment']

    unit.return_received_by = user
    unit.return_received_at = now
    return ['return_received_by', 'return_received_at', 'return_reason_type', 'comment']


def _apply_return_requested_fields(unit: FulfillmentUnit, _user, _from_status: str, comment: str, _now) -> list[str]:
    unit.comment = comment
    return ['comment']


def _apply_returned_fields(unit: FulfillmentUnit, user, _from_status: str, _comment: str, now) -> list[str]:
    unit.returned_by = user
    unit.returned_at = now
    return ['returned_by', 'returned_at']


def _apply_return_rejected_fields(unit: FulfillmentUnit, user, _from_status: str, comment: str, now) -> list[str]:
    unit.return_rejected_by = user
    unit.return_rejected_at = now
    unit.return_rejection_reason = comment
    unit.comment = comment
    return ['return_rejected_by', 'return_rejected_at', 'return_rejection_reason', 'comment']


def _apply_refused_at_receipt_fields(unit: FulfillmentUnit, _user, _from_status: str, comment: str, _now) -> list[str]:
    unit.comment = comment
    return ['comment']


def _apply_lost_fields(unit: FulfillmentUnit, _user, _from_status: str, comment: str, _now) -> list[str]:
    unit.problem_reason = comment or 'Товар потерян'
    return ['problem_reason']


def _apply_canceled_fields(unit: FulfillmentUnit, _user, _from_status: str, comment: str, _now) -> list[str]:
    unit.comment = comment or 'Возврат аннулирован'
    return ['comment']


STATUS_FIELD_APPLIERS = {
    FulfillmentUnitStatusChoices.DELIVERED: _apply_delivered_fields,
    FulfillmentUnitStatusChoices.DAMAGED: _apply_damaged_fields,
    FulfillmentUnitStatusChoices.ISSUED: _apply_issued_fields,
    FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER: _apply_returning_from_carrier_fields,
    FulfillmentUnitStatusChoices.RETURN_PENDING: _apply_return_pending_fields,
    FulfillmentUnitStatusChoices.RETURN_REQUESTED: _apply_return_requested_fields,
    FulfillmentUnitStatusChoices.RETURNED: _apply_returned_fields,
    FulfillmentUnitStatusChoices.RETURN_REJECTED: _apply_return_rejected_fields,
    FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT: _apply_refused_at_receipt_fields,
    FulfillmentUnitStatusChoices.LOST: _apply_lost_fields,
    FulfillmentUnitStatusChoices.CANCELED: _apply_canceled_fields,
}


def set_unit_status(
    *,
    unit: FulfillmentUnit,
    status: FulfillmentUnitStatusChoices | str,
    user,
    comment: str = '',
    occurred_at=None,
) -> FulfillmentUnit:
    """Меняет статус единицы и пишет событие истории"""

    from_status = unit.status
    to_status = status.value if hasattr(status, 'value') else str(status)
    if from_status == to_status:
        return unit

    if to_status in {FulfillmentUnitStatusChoices.CANCELED, FulfillmentUnitStatusChoices.LOST} and not getattr(
        user, 'is_superuser', False
    ):
        raise PermissionDenied('Этот статус можно проставить только суперпользователю')
    if (
        to_status
        in {
            FulfillmentUnitStatusChoices.RETURN_REQUESTED,
            FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT,
            FulfillmentUnitStatusChoices.RETURN_WAIVED,
        }
        and not user.is_superuser
    ):
        raise PermissionDenied('Возврат может создать только суперпользователь')
    if to_status == FulfillmentUnitStatusChoices.RETURN_IN_TRANSIT and (
        not unit.return_tracking_number.strip() or not unit.return_shipped_at
    ):
        raise ValidationError('Укажите обратный трек-номер и дату отправки возврата')
    if to_status == FulfillmentUnitStatusChoices.RETURN_WAIVED and not comment.strip():
        raise ValidationError('Укажите причину, по которой товар оставлен клиенту')
    if to_status == FulfillmentUnitStatusChoices.RETURN_REJECTED and not comment.strip():
        raise ValidationError('Укажите причину отказа в возврате')

    _unit_machine.validate(from_status, to_status)

    now = occurred_at or timezone.now()
    update_fields = ['status', 'updated_at']
    unit.status = to_status

    apply_fields = STATUS_FIELD_APPLIERS.get(to_status)
    if apply_fields:
        update_fields.extend(apply_fields(unit, user, from_status, comment, now))

    unit.full_clean()
    unit.save(update_fields=update_fields)
    FulfillmentEvent.objects.create(
        unit=unit,
        event_type=FulfillmentEventTypeChoices.STATUS_CHANGED,
        from_status=from_status,
        to_status=to_status,
        created_by=user,
        happened_at=now,
        comment=comment,
    )

    # Первое физическое движение единицы со склада: списываем резерв и остаток
    if from_status == FulfillmentUnitStatusChoices.CREATED and to_status in STOCK_COMMIT_STATUSES:
        from order.services import commit_order_item_unit

        with transaction.atomic():
            commit_order_item_unit(unit.order_item)

    # Когда все единицы приняты в ПВЗ — автоматически переводим заказ в следующий рабочий статус.
    if to_status == FulfillmentUnitStatusChoices.DELIVERED:
        if unit.order.status == OrderStatusChoices.CANCELED:
            return set_unit_status(
                unit=unit,
                status=FulfillmentUnitStatusChoices.RETURN_PENDING,
                user=user,
                comment='Заказ отменён',
            )
        _maybe_advance_after_receiving(unit, user)
    elif to_status == FulfillmentUnitStatusChoices.RETURNED and unit.network_pickup_point_id:
        try:
            from pickup import services as pickup_services

            pickup_services.accrue_pickup_supplier_return_charges(
                order=unit.order,
                pickup_point=unit.network_pickup_point,
                created_by=user,
            )
        except Exception:
            logger.exception('Failed to accrue pickup return reward for order %s', unit.order_id)

    return unit


@transaction.atomic
def refuse_canceled_unit_at_receipt(*, unit: FulfillmentUnit, user) -> FulfillmentUnit:
    """Фиксирует физический отказ от товара отменённого заказа при курьере"""

    if unit.order.status != OrderStatusChoices.CANCELED:
        raise ValidationError('Отказаться при курьере можно только от товара отменённого заказа')
    require_unit_permission(user, unit, PickupPointPermission.ORDERS_RECEIVE)
    return set_unit_status(
        unit=unit,
        status=FulfillmentUnitStatusChoices.REFUSED_AT_RECEIPT,
        user=user,
        comment='Курьер физически забрал товар обратно',
    )


def _maybe_advance_after_receiving(unit: FulfillmentUnit, user) -> None:
    """Если ни одна единица заказа больше не находится в ожидании, двигает заказ дальше"""
    from order.services import can_transition, change_order_status

    order_id = unit.order_id  # FulfillmentUnit имеет прямой FK на Order

    try:
        order = Order.objects.only('id', 'status', 'delivery_method').get(pk=order_id)
    except Order.DoesNotExist:
        return

    if order.status == OrderStatusChoices.NEW:
        return

    still_awaiting = FulfillmentUnit.objects.filter(
        order_item__order_id=order_id,
        status__in=_AWAITING_STATUSES,
    ).exists()
    if still_awaiting:
        if can_transition(order.status, OrderStatusChoices.ASSEMBLING):
            change_order_status(order, OrderStatusChoices.ASSEMBLING, user=user, comment='Часть товаров принята в ПВЗ')
        return

    target_status = (
        OrderStatusChoices.AWAITING_ASSEMBLY
        if order.delivery_method in CARRIER_DELIVERY_METHODS
        else OrderStatusChoices.READY_FOR_PICKUP
    )
    if can_transition(order.status, target_status):
        change_order_status(order, target_status, user=user, comment='Все товары приняты в ПВЗ')


def _find_customer_refund_payment(unit: FulfillmentUnit):
    from payment.models import PaymentStatusChoices

    paid_statuses = {PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED}
    session = (
        unit.order.issue_sessions.filter(taken_units=unit, payment__status__in=paid_statuses)
        .select_related('payment')
        .order_by('-created_at')
        .first()
    )
    if session and session.payment_id:
        return session.payment

    return unit.order.payments.filter(status__in=paid_statuses).order_by('-paid_at', '-created_at').first()


def refund_customer_return_unit(*, unit: FulfillmentUnit, user) -> FulfillmentUnit:
    """Возвращает клиенту деньги за принятую возвратную единицу и фиксирует результат в unit"""

    if not user.is_superuser:
        raise PermissionDenied('Деньги клиенту может вернуть только суперпользователь')
    if unit.status not in {FulfillmentUnitStatusChoices.RETURN_PENDING, FulfillmentUnitStatusChoices.RETURNED}:
        raise ValidationError('Вернуть деньги можно только после приёма возврата от клиента')
    if unit.customer_refunded_at:
        raise ValidationError('Деньги по этой единице уже возвращены клиенту')

    payment = _find_customer_refund_payment(unit)
    if payment is None:
        raise ValidationError('Не найден оплаченный платеж для возврата')

    from payment.services import refund_units

    refund_units(payment, [unit], strict=True)
    unit.customer_refund_payment = payment
    unit.customer_refunded_by = user
    unit.save(
        update_fields=[
            'customer_refund_payment',
            'customer_refunded_by',
            'updated_at',
        ]
    )
    FulfillmentEvent.objects.create(
        unit=unit,
        event_type=FulfillmentEventTypeChoices.COMMENT,
        created_by=user,
        comment='Возврат клиенту передан на обработку ЮKassa',
    )
    return unit


def set_order_remaining_created_units_to_in_transit(order_id: int, user, _now) -> None:
    """Переводит оставшиеся CREATED единицы заказа в IN_TRANSIT при начале приемки"""
    units_to_transit = list(
        FulfillmentUnit.objects.filter(order_id=order_id, status=FulfillmentUnitStatusChoices.CREATED).select_related(
            'order_item'
        )
    )
    for unit in units_to_transit:
        set_unit_status(
            unit=unit,
            status=FulfillmentUnitStatusChoices.IN_TRANSIT,
            user=user,
            comment='Заказ начал поступать в ПВЗ',
        )


def confirm_supplier_return_handover(
    *,
    supplier_return: SupplierReturn,
    units,
    user,
) -> list[FulfillmentUnit]:
    """Подтверждает физическую передачу выбранных единиц поставщику по документу возврата.

    Менеджер ПВЗ отмечает фактически переданные позиции согласованного (DRAFT) возврата.
    Выбранные единицы в статусе RETURN_PENDING переводятся в RETURNED. Когда в документе
    не остаётся ни одной единицы в статусе RETURN_PENDING, документ закрывается (COMPLETED).
    """

    if supplier_return.status != SupplierReturnStatusChoices.DRAFT:
        raise ValidationError('Этот возврат уже закрыт')

    unit_ids = {unit.pk for unit in units}
    if not unit_ids:
        raise ValidationError('Выберите хотя бы одну позицию для передачи поставщику')

    with transaction.atomic():
        handover_units = list(
            supplier_return.units.select_for_update(of=('self',))
            .filter(pk__in=unit_ids, status=FulfillmentUnitStatusChoices.RETURN_PENDING)
            .select_related('network_pickup_point', 'order')
        )
        if not handover_units:
            raise ValidationError('Нет подходящих позиций для передачи поставщику')

        for unit in handover_units:
            require_unit_permission(user, unit, PickupPointPermission.ORDERS_RECEIVE)
            set_unit_status(
                unit=unit,
                status=FulfillmentUnitStatusChoices.RETURNED,
                user=user,
                comment=f'Передан поставщику по возврату #{supplier_return.pk}',
            )

        has_pending = supplier_return.units.filter(status=FulfillmentUnitStatusChoices.RETURN_PENDING).exists()
        if not has_pending:
            supplier_return.status = SupplierReturnStatusChoices.COMPLETED
            supplier_return.completed_by = user
            supplier_return.completed_at = timezone.now()
            supplier_return.save(update_fields=['status', 'completed_by', 'completed_at', 'updated_at'])

    return handover_units


@transaction.atomic
def apply_order_item_action(
    *,
    user,
    order: Order,
    order_item_id: int,
    action: str,
    count: int,
    comment: str = '',
) -> list[FulfillmentUnit]:
    """Применяет рабочее действие к указанному количеству единиц позиции"""

    action_config = FULFILLMENT_ACTIONS.get(action)
    if not action_config:
        raise ValidationError('Неизвестное действие с позицией заказа')
    if count < 1:
        raise ValidationError('Количество должно быть больше нуля')
    if action_config.get('comment_required') and not comment.strip():
        raise ValidationError('Укажите причину')

    allowed_statuses = action_config['allowed_statuses']
    units = list(
        FulfillmentUnit.objects.select_for_update(of=('self',))
        .select_related('network_pickup_point', 'order_item', 'product')
        .filter(order=order, order_item_id=order_item_id, status__in=allowed_statuses)
        .order_by('unit_number')[:count]
    )
    if len(units) < count:
        raise ValidationError('Недостаточно единиц в подходящем статусе')

    for unit in units:
        if not can_apply_unit_action(user, unit, action):
            raise PermissionDenied('Недостаточно прав для выполнения действия')

    event_comment = comment.strip() or action_config['default_comment']
    updated_units = [
        set_unit_status(unit=unit, status=action_config['target_status'], user=user, comment=event_comment)
        for unit in units
    ]

    if action in ('delivered', 'damaged'):
        now = timezone.now()
        set_order_remaining_created_units_to_in_transit(order.pk, user, now)

    if action == 'issued':
        from pickup import services as pickup_services

        pickup_point = updated_units[0].network_pickup_point if updated_units[0].network_pickup_point_id else None
        if pickup_point:
            pickup_services.accrue_pickup_service_charges(order=order, pickup_point=pickup_point, created_by=user)

    return updated_units


def get_order_work_status(order: Order) -> str:
    """Возвращает человекочитаемый операционный статус заказа"""

    units = list(order.fulfillment_units.all())
    if not units:
        return 'Нет единиц выполнения'

    statuses = Counter(unit.status for unit in units)
    if statuses.get(FulfillmentUnitStatusChoices.IN_TRANSIT) or statuses.get(FulfillmentUnitStatusChoices.CREATED):
        if statuses.get(FulfillmentUnitStatusChoices.DELIVERED):
            return 'Частично собран'
        return 'В пути'
    if (
        statuses.get(FulfillmentUnitStatusChoices.DELIVERED)
        and sum(statuses.values()) == statuses[FulfillmentUnitStatusChoices.DELIVERED]
    ):
        return 'Готов к выдаче'
    if statuses.get(FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER):
        return 'Возвращается от ТК'
    if not any(status in FULFILLMENT_UNIT_OPEN_STATUSES for status in statuses):
        return 'Завершен'
    return 'В работе'


def build_order_item_groups(order: Order) -> list[dict]:
    """Группирует единицы выполнения для рабочей карточки заказа"""

    units = list(
        order.fulfillment_units.select_related('order_item', 'product').order_by('order_item_id', 'unit_number')
    )
    units_by_item: dict[int, list[FulfillmentUnit]] = {}
    for unit in units:
        units_by_item.setdefault(unit.order_item_id, []).append(unit)

    groups = []
    for order_item in OrderItem.objects.filter(order=order).select_related('product').order_by('id'):
        item_units = units_by_item.get(order_item.pk, [])
        status_counts = Counter(unit.status for unit in item_units)
        awaiting_count = (
            status_counts[FulfillmentUnitStatusChoices.CREATED] + status_counts[FulfillmentUnitStatusChoices.IN_TRANSIT]
        )
        delivered_count = status_counts[FulfillmentUnitStatusChoices.DELIVERED]
        groups.append(
            {
                'order_item': order_item,
                'product': order_item.product,
                'quantity': order_item.quantity,
                'units': item_units,
                'status_counts': status_counts,
                'awaiting_count': awaiting_count,
                'delivered_count': delivered_count,
                'issued_count': status_counts[FulfillmentUnitStatusChoices.ISSUED],
                'damaged_count': status_counts[FulfillmentUnitStatusChoices.DAMAGED],
                'return_requested_count': status_counts[FulfillmentUnitStatusChoices.RETURN_REQUESTED],
                'returning_from_carrier_count': status_counts[FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER],
                'return_pending_count': status_counts[FulfillmentUnitStatusChoices.RETURN_PENDING],
                'returned_count': status_counts[FulfillmentUnitStatusChoices.RETURNED],
                'return_rejected_count': status_counts[FulfillmentUnitStatusChoices.RETURN_REJECTED],
                'lost_count': status_counts[FulfillmentUnitStatusChoices.LOST],
            }
        )

    return groups


def _find_delivery_candidates(
    schedules: list,
    placement_time: datetime,
    _make_dt,
    _next_weekday,
) -> list[datetime]:
    """Находит возможные времена доставки для одного склада"""
    from datetime import timedelta

    candidates: list[datetime] = []

    for entry in schedules:
        # Срочная доставка
        if entry.supports_urgent and entry.urgent_cutoff_time and placement_time.isoweekday() == entry.weekday:
            today_cutoff = _make_dt(placement_time.date(), entry.urgent_cutoff_time)
            if placement_time <= today_cutoff:
                candidates.append(placement_time + timedelta(minutes=entry.urgent_delivery_minutes))

        # Обычные окна: проверяем текущую и следующую неделю
        this_week_delivery = _next_weekday(placement_time.date(), entry.weekday)
        for delivery_date in (this_week_delivery, this_week_delivery + timedelta(days=7)):
            cutoff_date = delivery_date + timedelta(days=entry.order_cutoff_day_offset)
            cutoff_dt = _make_dt(cutoff_date, entry.order_cutoff_time)
            if placement_time <= cutoff_dt and _make_dt(delivery_date, entry.delivery_window_end) >= placement_time:
                candidates.append(_make_dt(delivery_date, entry.delivery_window_end))

    return candidates


def calculate_delivery_deadline(
    order: Order,
    placement_time: datetime | None = None,
) -> datetime | None:
    """Рассчитывает срок доставки заказа с учётом графиков всех складов

    Для каждого склада из позиций заказа находит подходящее окно доставки
    до сетевого ПВЗ заказа и возвращает максимальное время прибытия
    (заказ считается доставленным когда приехал последний склад)
    """
    from datetime import (
        date,
        datetime as dt,
        timedelta,
    )

    from django.utils import timezone as tz

    from seller.models import WarehouseDeliverySchedule

    if placement_time is None:
        placement_time = tz.now() + timedelta(minutes=15)

    pickup_point_id = order.network_pickup_point_id
    if not pickup_point_id:
        return None
    placement_time = placement_time.astimezone(
        order.network_pickup_point.city.get_timezone() or tz.get_default_timezone()
    )

    warehouse_ids = set(order.items.values_list('warehouse_id', flat=True).distinct())
    if not warehouse_ids:
        return None

    schedules = WarehouseDeliverySchedule.objects.filter(
        warehouse_id__in=warehouse_ids,
        pickup_point_id=pickup_point_id,
        is_active=True,
    ).order_by('warehouse_id', 'weekday', 'delivery_window_start')

    schedules_by_warehouse: dict[int, list[WarehouseDeliverySchedule]] = {}
    for s in schedules:
        schedules_by_warehouse.setdefault(s.warehouse_id, []).append(s)

    def _next_weekday(after: date, weekday: int) -> date:
        days_ahead = weekday - after.isoweekday()
        if days_ahead < 0:
            days_ahead += 7
        return after + timedelta(days=days_ahead)

    def _make_dt(d: date, t) -> datetime:
        return tz.make_aware(dt.combine(d, t), timezone=placement_time.tzinfo)

    warehouse_delivery_times: list[datetime] = []

    for warehouse_id in warehouse_ids:
        wh_schedules = schedules_by_warehouse.get(warehouse_id, [])
        if not wh_schedules:
            return None

        candidates = _find_delivery_candidates(wh_schedules, placement_time, _make_dt, _next_weekday)
        if candidates:
            warehouse_delivery_times.append(min(candidates))
        else:
            return None

    if not warehouse_delivery_times:
        return None

    return max(warehouse_delivery_times)
