import logging

from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Q, Sum
from django.core.exceptions import ValidationError

from .models import (
    CashFlow,
    FinanceAccount,
    FinanceCategory,
    FinanceOperation,
    EmployeeRewardRule,
    EmployeeLedgerEntry,
    SupplierLedgerEntry,
    CashFlowDirectionChoices,
    OPERATION_CATEGORY_KINDS,
    RewardCalculationChoices,
    EmployeeLedgerKindChoices,
    FinanceAccountTypeChoices,
    SupplierLedgerKindChoices,
    FinanceOperationTypeChoices,
    EmployeeRewardTriggerChoices,
    FinanceOperationStatusChoices,
)


logger = logging.getLogger(__name__)


def resolve_category(
    *, category: FinanceCategory | None = None, category_code: str = '', seller=None, kind: str = ''
) -> FinanceCategory | None:
    """Возвращает статью учёта по объекту или коду с учётом продавца и вида"""

    if category:
        _validate_category(category=category, seller=seller, kind=kind)
        return category

    if not category_code:
        return None

    queryset = FinanceCategory.objects.filter(code=category_code, is_active=True)
    if seller:
        resolved_category = queryset.filter(seller=seller).first() or queryset.filter(seller__isnull=True).first()
    else:
        resolved_category = queryset.filter(seller__isnull=True).first()

    if not resolved_category:
        raise ValidationError({'category': f'Статья учёта с кодом {category_code!r} не найдена'})

    _validate_category(category=resolved_category, seller=seller, kind=kind)
    return resolved_category


@transaction.atomic
def create_operation(
    *,
    operation_type: str,
    amount: int,
    seller=None,
    employee=None,
    order=None,
    payment=None,
    supplier_order=None,
    pickup_charge=None,
    supplier_code: str = '',
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
    cash_flow_direction: str = '',
    account_from: FinanceAccount | None = None,
    account_to: FinanceAccount | None = None,
    employee_entry_kind: str = '',
    supplier_entry_kind: str = '',
) -> FinanceOperation:
    """Создаёт финансовую операцию и связанные строки ДДС и взаиморасчётов"""

    seller = _resolve_operation_seller(seller=seller, order=order)
    category = resolve_category(
        category=category,
        category_code=category_code,
        seller=seller,
        kind=OPERATION_CATEGORY_KINDS.get(operation_type, ''),
    )
    operation_data = {
        'type': operation_type,
        'status': status,
        'amount': amount,
        'seller': seller,
        'employee': employee,
        'order': order,
        'payment': payment,
        'supplier_order': supplier_order,
        'pickup_charge': pickup_charge,
        'category': category,
        'comment': comment,
        'created_by': created_by,
        'posted_by': created_by if status == FinanceOperationStatusChoices.POSTED else None,
        'canceled_by': created_by if status == FinanceOperationStatusChoices.CANCELED else None,
    }
    if occurred_at is not None:
        operation_data['occurred_at'] = occurred_at

    operation = FinanceOperation(**operation_data)
    _clean_and_save(operation)

    if cash_flow_direction:
        cash_flow = CashFlow(
            operation=operation,
            direction=cash_flow_direction,
            account_from=account_from,
            account_to=account_to,
            amount=amount,
            comment=comment,
        )
        _clean_and_save(cash_flow)

    if employee_entry_kind:
        employee_entry = EmployeeLedgerEntry(
            operation=operation,
            employee=employee,
            kind=employee_entry_kind,
            amount=amount,
            seller=seller,
            order=order,
            comment=comment,
        )
        _clean_and_save(employee_entry)

    if supplier_entry_kind:
        supplier_entry = SupplierLedgerEntry(
            operation=operation,
            supplier_code=supplier_code or (supplier_order.supplier_code if supplier_order else ''),
            supplier_order=supplier_order,
            kind=supplier_entry_kind,
            amount=amount,
            comment=comment,
        )
        _clean_and_save(supplier_entry)

    return operation


def record_income(
    *,
    amount: int,
    account_to: FinanceAccount,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует приход денег на счёт"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.MANUAL_INCOME,
        amount=amount,
        seller=seller,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.INCOME,
        account_to=account_to,
    )


def record_expense(
    *,
    amount: int,
    account_from: FinanceAccount,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует расход денег со счёта"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.MANUAL_EXPENSE,
        amount=amount,
        seller=seller,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.OUTCOME,
        account_from=account_from,
    )


def record_write_off(
    *,
    amount: int,
    account_from: FinanceAccount,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует списание денег со счёта"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.WRITE_OFF,
        amount=amount,
        seller=seller,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.OUTCOME,
        account_from=account_from,
    )


def transfer_between_accounts(
    *,
    amount: int,
    account_from: FinanceAccount,
    account_to: FinanceAccount,
    seller=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует перевод между двумя финансовыми счетами"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.TRANSFER,
        amount=amount,
        seller=seller,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.TRANSFER,
        account_from=account_from,
        account_to=account_to,
    )


def accrue_order_reward(
    *,
    amount: int,
    employee,
    order,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Начисляет сотруднику вознаграждение за выдачу заказа"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.ORDER_REWARD,
        amount=amount,
        employee=employee,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        employee_entry_kind=EmployeeLedgerKindChoices.ACCRUAL,
    )


def accrue_employee_bonus(
    *,
    amount: int,
    employee,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Начисляет сотруднику премию"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.BONUS,
        amount=amount,
        seller=seller,
        employee=employee,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        employee_entry_kind=EmployeeLedgerKindChoices.ACCRUAL,
    )


def apply_employee_penalty(
    *,
    amount: int,
    employee,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Начисляет сотруднику штраф"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.PENALTY,
        amount=amount,
        seller=seller,
        employee=employee,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        employee_entry_kind=EmployeeLedgerKindChoices.PENALTY,
    )


def pay_employee(
    *,
    amount: int,
    employee,
    account_from: FinanceAccount,
    seller=None,
    order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует выплату сотруднику и списание денег со счёта"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.EMPLOYEE_PAYOUT,
        amount=amount,
        seller=seller,
        employee=employee,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.OUTCOME,
        account_from=account_from,
        employee_entry_kind=EmployeeLedgerKindChoices.PAYOUT,
    )


def get_reward_rule_for_order(
    *, order, trigger: str = EmployeeRewardTriggerChoices.ORDER_ISSUED
) -> EmployeeRewardRule | None:
    """Возвращает наиболее точное активное правило вознаграждения для заказа"""

    rules = EmployeeRewardRule.objects.filter(
        Q(seller=order.seller) | Q(seller__isnull=True),
        Q(store=order.store) | Q(store__isnull=True),
        trigger=trigger,
        is_active=True,
    ).order_by('id')

    best_rule = None
    best_score = -1
    for rule in rules:
        score = 0
        if rule.seller_id == order.seller_id:
            score += 2
        if rule.store_id and rule.store_id == order.store_id:
            score += 4
        if score > best_score:
            best_rule = rule
            best_score = score

    return best_rule


def calculate_reward_amount(rule: EmployeeRewardRule, order) -> int:
    """Рассчитывает сумму вознаграждения по правилу и заказу"""

    if rule.calculation == RewardCalculationChoices.FIXED:
        return int(rule.amount or 0)

    if rule.calculation == RewardCalculationChoices.PERCENT:
        amount = Decimal(order.total_snapshot) * Decimal(rule.percent or 0) / Decimal(100)
        return int(amount.to_integral_value(rounding=ROUND_HALF_UP))

    raise ValidationError({'calculation': 'Неизвестный способ расчёта вознаграждения'})


def create_order_reward_for_order(
    *,
    order,
    employee,
    reward_rule: EmployeeRewardRule | None = None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation | None:
    """Создаёт начисление вознаграждения за выдачу заказа, если найдено правило"""

    reward_rule = reward_rule or get_reward_rule_for_order(order=order)
    if not reward_rule:
        return None

    amount = calculate_reward_amount(reward_rule, order)
    if amount < 1:
        raise ValidationError({'amount': 'Сумма вознаграждения должна быть больше нуля'})

    if not comment:
        comment = f'Вознаграждение за выдачу заказа #{order.number}'

    return accrue_order_reward(
        amount=amount,
        employee=employee,
        order=order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment,
        status=status,
    )


#: Сопоставление провайдера платежа с типом финансового счёта для прихода
PAYMENT_PROVIDER_ACCOUNT_TYPES = {
    'yookassa': FinanceAccountTypeChoices.ACQUIRING,
    'card_transfer': FinanceAccountTypeChoices.BANK,
    'external_platform': FinanceAccountTypeChoices.BANK,
    'manual': FinanceAccountTypeChoices.CASH,
}


def _find_account(*, account_type: str, seller=None) -> FinanceAccount | None:
    """Возвращает активный счёт нужного типа: сначала счёт продавца, затем общий"""

    queryset = FinanceAccount.objects.filter(type=account_type, is_active=True)
    if seller is not None:
        account = queryset.filter(seller=seller).order_by('id').first()
        if account:
            return account

    return queryset.filter(seller__isnull=True).order_by('id').first()


@transaction.atomic
def record_order_payment_income(payment, *, created_by=None) -> FinanceOperation | None:
    """Создаёт приход по оплаченному платежу заказа (идемпотентно).

    Счёт зачисления подбирается по провайдеру платежа (эквайринг/банк/касса).
    Если подходящего счёта нет — операция не создаётся, пишется warning:
    оплату это не блокирует, проводку можно завести вручную.
    """

    existing = FinanceOperation.objects.filter(
        payment=payment,
        type=FinanceOperationTypeChoices.ORDER_INCOME,
    ).first()
    if existing:
        return existing

    amount = payment.paid_amount or payment.amount
    if amount < 1:
        return None

    order = payment.order
    account_type = PAYMENT_PROVIDER_ACCOUNT_TYPES.get(payment.provider, FinanceAccountTypeChoices.BANK)
    account = _find_account(account_type=account_type, seller=order.seller)
    if account is None:
        logger.warning(
            'No active %s finance account for payment %s income, operation skipped',
            account_type,
            payment.pk,
        )
        return None

    return create_operation(
        operation_type=FinanceOperationTypeChoices.ORDER_INCOME,
        amount=amount,
        order=order,
        payment=payment,
        created_by=created_by,
        comment=f'Оплата заказа #{order.number} ({payment.get_provider_display()})',
        cash_flow_direction=CashFlowDirectionChoices.INCOME,
        account_to=account,
    )


@transaction.atomic
def record_payment_refund_expense(refund, *, account=None):
    """Создаёт расход по подтверждённому возврату на счёте исходного платежа"""
    if refund.finance_operation_id:
        return refund.finance_operation
    payment = refund.payment
    income = FinanceOperation.objects.filter(payment=payment, type=FinanceOperationTypeChoices.ORDER_INCOME).first()
    if account is None and income:
        cash_flow = income.cash_flows.filter(direction=CashFlowDirectionChoices.INCOME).first()
        account = cash_flow.account_to if cash_flow else None
    if account is None:
        account = _find_account(
            account_type=PAYMENT_PROVIDER_ACCOUNT_TYPES.get(payment.provider, FinanceAccountTypeChoices.BANK),
            seller=payment.order.seller,
        )
    if account is None:
        logger.warning('No finance account for refund %s, expense skipped', refund.pk)
        return None
    if (
        not account.is_active
        or account.seller_id not in {None, payment.order.seller_id}
        or account.type
        not in {FinanceAccountTypeChoices.CASH, FinanceAccountTypeChoices.BANK, FinanceAccountTypeChoices.ACQUIRING}
    ):
        raise ValidationError('Счёт списания недоступен для продавца заказа')
    return create_operation(
        operation_type=FinanceOperationTypeChoices.ORDER_REFUND,
        amount=refund.amount,
        order=payment.order,
        payment=payment,
        created_by=refund.recorded_by,
        occurred_at=refund.occurred_at,
        comment=f'Возврат #{refund.pk} по заказу #{payment.order.number}. {refund.comment}',
        cash_flow_direction=CashFlowDirectionChoices.OUTCOME,
        account_from=account,
    )


@transaction.atomic
def record_supplier_purchase(supplier_order, *, created_by=None) -> FinanceOperation | None:
    """Создаёт обязательство перед поставщиком по оформленному заказу (идемпотентно).

    Сумма - сумма закупочных цен позиций. Позиции без закупочной цены
    не учитываются (их стоимость уточняется корректировкой).
    """

    existing = FinanceOperation.objects.filter(
        supplier_order=supplier_order,
        type=FinanceOperationTypeChoices.SUPPLIER_PURCHASE,
    ).first()
    if existing:
        return existing

    amount = sum((item.purchase_price or 0) * item.quantity for item in supplier_order.items.all())
    if amount < 1:
        logger.warning(
            'SupplierOrder %s has no purchase prices, supplier purchase operation skipped',
            supplier_order.pk,
        )
        return None

    comment = f'Закупка у поставщика «{supplier_order.get_supplier_code_display()}»'
    if supplier_order.external_id:
        comment += f', заказ {supplier_order.external_id}'

    return create_operation(
        operation_type=FinanceOperationTypeChoices.SUPPLIER_PURCHASE,
        amount=amount,
        order=supplier_order.order,
        supplier_order=supplier_order,
        supplier_code=supplier_order.supplier_code,
        created_by=created_by,
        comment=comment,
        supplier_entry_kind=SupplierLedgerKindChoices.ACCRUAL,
    )


@transaction.atomic
def record_pickup_service_charge(charge, *, created_by=None) -> FinanceOperation | None:
    """Создаёт обязательство перед ПВЗ по начислению за выдачу (идемпотентно).

    Начисление пересчитывается при довыдаче единиц (`update_or_create`
    в pickup.services), поэтому сумма существующей операции синхронизируется
    с актуальной суммой начисления.
    """

    from pickup.models import PickupServiceChargeStatusChoices

    if charge.status != PickupServiceChargeStatusChoices.ACCRUED:
        return None
    if charge.amount < 1:
        return None

    existing = FinanceOperation.objects.filter(
        pickup_charge=charge,
        type=FinanceOperationTypeChoices.PICKUP_REWARD,
    ).first()
    if existing:
        if existing.amount != charge.amount:
            existing.amount = charge.amount
            existing.save(update_fields=['amount', 'updated_at'])
            logger.info(
                'Pickup charge %s amount changed, finance operation %s synced to %s',
                charge.pk,
                existing.pk,
                charge.amount,
            )
        return existing

    charge_type = getattr(charge, 'charge_type', '')
    if charge_type == 'supplier_return':
        comment = f'Вознаграждение ПВЗ «{charge.pickup_point}» за возврат поставщику заказа #{charge.order.number}'
    else:
        comment = f'Вознаграждение ПВЗ «{charge.pickup_point}» за выдачу заказа #{charge.order.number}'

    return create_operation(
        operation_type=FinanceOperationTypeChoices.PICKUP_REWARD,
        amount=charge.amount,
        seller=charge.seller,
        order=charge.order,
        pickup_charge=charge,
        created_by=created_by,
        comment=comment,
    )


def pay_supplier(
    *,
    amount: int,
    supplier_code: str,
    account_from: FinanceAccount,
    supplier_order=None,
    category: FinanceCategory | None = None,
    category_code: str = '',
    created_by=None,
    occurred_at=None,
    comment: str = '',
    status: str = FinanceOperationStatusChoices.POSTED,
) -> FinanceOperation:
    """Фиксирует оплату поставщику: расход со счёта и погашение обязательства"""

    return create_operation(
        operation_type=FinanceOperationTypeChoices.SUPPLIER_PAYOUT,
        amount=amount,
        supplier_code=supplier_code,
        supplier_order=supplier_order,
        category=category,
        category_code=category_code,
        created_by=created_by,
        occurred_at=occurred_at,
        comment=comment or f'Оплата поставщику «{supplier_code}»',
        status=status,
        cash_flow_direction=CashFlowDirectionChoices.OUTCOME,
        account_from=account_from,
        supplier_entry_kind=SupplierLedgerKindChoices.PAYOUT,
    )


def get_supplier_balance(supplier_code: str) -> dict[str, int]:
    """Возвращает взаиморасчёты с поставщиком: начислено, оплачено, баланс (наш долг)"""

    rows = (
        SupplierLedgerEntry.objects.filter(
            supplier_code=supplier_code,
            operation__status=FinanceOperationStatusChoices.POSTED,
        )
        .values('kind')
        .annotate(total=Sum('amount'))
    )
    totals = {row['kind']: row['total'] or 0 for row in rows}
    accrued = totals.get(SupplierLedgerKindChoices.ACCRUAL, 0)
    paid = totals.get(SupplierLedgerKindChoices.PAYOUT, 0)

    return {'accrued': accrued, 'paid': paid, 'balance': accrued - paid}


def _validate_category(*, category: FinanceCategory, seller=None, kind: str = '') -> None:
    """Проверяет соответствие статьи учёта продавцу и виду операции"""

    if kind and category.kind != kind:
        raise ValidationError({'category': 'Статья учёта не подходит для типа операции'})

    if category.seller_id and not seller:
        raise ValidationError({'seller': 'Для статьи учёта продавца нужно указать продавца'})

    if category.seller_id and category.seller_id != seller.pk:
        raise ValidationError({'category': 'Статья учёта должна принадлежать выбранному продавцу'})


def _resolve_operation_seller(*, seller=None, order=None):
    """Заполняет продавца из заказа, если он не передан явно"""

    if not seller and order:
        seller = order.seller

    return seller


def _clean_and_save(obj):
    """Валидирует модель перед сохранением и возвращает сохранённый объект"""

    obj.full_clean()
    obj.save()
    return obj
