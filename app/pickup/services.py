import logging

from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from pickup.models import (
    PickupPoint,
    PickupServiceCharge,
    PickupPointSellerContract,
    PickupContractStatusChoices,
    PickupFeeCalculationChoices,
    PickupServiceChargeTypeChoices,
)
from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices
from pickup.permissions import get_user_pickup_points


logger = logging.getLogger(__name__)

PICKUP_SERVICE_CHARGEABLE_STATUSES = (
    FulfillmentUnitStatusChoices.ISSUED,
    FulfillmentUnitStatusChoices.IN_DELIVERY,
)


def get_accessible_pickup_points(user):
    """Возвращает queryset сетевых ПВЗ, доступных пользователю"""

    return get_user_pickup_points(user)


def _round_money(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def calculate_pickup_service_charge_amount(*, order, contract: PickupPointSellerContract) -> tuple[int, int]:
    """Считает начисление ПВЗ по выданным или переданным в доставку единицам заказа"""

    completed_units = FulfillmentUnit.objects.filter(
        order=order,
        network_pickup_point=contract.pickup_point,
        seller=contract.seller,
        status__in=PICKUP_SERVICE_CHARGEABLE_STATUSES,
    ).select_related('order_item')

    order_amount = sum(unit.retail_amount for unit in completed_units)
    profit_amount = sum(unit.profit_amount for unit in completed_units)

    if contract.issue_fee_calculation == PickupFeeCalculationChoices.FIXED:
        amount = contract.issue_fee_value
        basis_amount = order_amount
    elif contract.issue_fee_calculation == PickupFeeCalculationChoices.ORDER_PERCENT:
        amount = Decimal(order_amount) * contract.issue_fee_value / Decimal(100)
        basis_amount = order_amount
    else:
        basis_amount = max(profit_amount, 0)
        amount = Decimal(basis_amount) * contract.issue_fee_value / Decimal(100)

    if contract.issue_fee_calculation != PickupFeeCalculationChoices.FIXED:
        if contract.min_amount is not None and amount < contract.min_amount:
            amount = contract.min_amount
        if contract.max_amount is not None and amount > contract.max_amount:
            amount = contract.max_amount

    return _round_money(amount), basis_amount


def _order_has_issued_units(order) -> bool:
    return FulfillmentUnit.objects.filter(order=order, issued_at__isnull=False).exists()


@transaction.atomic
def accrue_pickup_service_charges(*, order, pickup_point: PickupPoint, created_by=None) -> list[PickupServiceCharge]:
    """Начисляет вознаграждение ПВЗ за выданные или переданные в доставку единицы"""

    completed_units = FulfillmentUnit.objects.filter(
        order=order,
        network_pickup_point=pickup_point,
        status__in=PICKUP_SERVICE_CHARGEABLE_STATUSES,
    )
    seller_ids = completed_units.values_list('seller_id', flat=True).distinct()
    charges = []

    for seller_id in seller_ids:
        contract = PickupPointSellerContract.objects.filter(
            pickup_point=pickup_point,
            seller_id=seller_id,
            status=PickupContractStatusChoices.ACTIVE,
            is_active=True,
        ).first()
        if not contract:
            continue

        amount, basis_amount = calculate_pickup_service_charge_amount(order=order, contract=contract)
        charge, _ = PickupServiceCharge.objects.update_or_create(
            order=order,
            contract=contract,
            charge_type=PickupServiceChargeTypeChoices.ISSUE,
            defaults={
                'pickup_point': pickup_point,
                'seller': contract.seller,
                'calculation': contract.issue_fee_calculation,
                'fee_value_snapshot': contract.issue_fee_value,
                'basis_amount_snapshot': basis_amount,
                'amount': amount,
                'calculated_at': timezone.now(),
                'created_by': created_by,
            },
        )
        charges.append(charge)

        # Финансы: обязательство перед ПВЗ (идемпотентно, сумма синхронизируется
        # при пересчёте). Ошибка проводки не должна ломать выдачу заказа.
        try:
            from finance.services import record_pickup_service_charge

            record_pickup_service_charge(charge, created_by=created_by)
        except Exception:
            logger.exception('Failed to record finance operation for pickup charge %s', charge.pk)

    return charges


@transaction.atomic
def accrue_pickup_supplier_return_charges(
    *, order, pickup_point: PickupPoint, created_by=None
) -> list[PickupServiceCharge]:
    """Начисляет ПВЗ вознаграждение за полностью невыкупленный заказ"""

    if not pickup_point or _order_has_issued_units(order):
        return []

    returned_units = FulfillmentUnit.objects.filter(
        order=order,
        network_pickup_point=pickup_point,
        status=FulfillmentUnitStatusChoices.RETURNED,
    )
    seller_ids = returned_units.values_list('seller_id', flat=True).distinct()
    charges = []

    for seller_id in seller_ids:
        contract = PickupPointSellerContract.objects.filter(
            pickup_point=pickup_point,
            seller_id=seller_id,
            status=PickupContractStatusChoices.ACTIVE,
            is_active=True,
        ).first()
        if not contract:
            continue

        amount = _round_money(contract.return_fee_value)
        if amount < 1:
            continue

        charge, _ = PickupServiceCharge.objects.update_or_create(
            order=order,
            contract=contract,
            charge_type=PickupServiceChargeTypeChoices.SUPPLIER_RETURN,
            defaults={
                'pickup_point': pickup_point,
                'seller': contract.seller,
                'calculation': PickupFeeCalculationChoices.FIXED,
                'fee_value_snapshot': contract.return_fee_value,
                'basis_amount_snapshot': 0,
                'amount': amount,
                'calculated_at': timezone.now(),
                'created_by': created_by,
            },
        )
        charges.append(charge)

        try:
            from finance.services import record_pickup_service_charge

            record_pickup_service_charge(charge, created_by=created_by)
        except Exception:
            logger.exception('Failed to record finance operation for pickup return charge %s', charge.pk)

    return charges
