from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError, PermissionDenied

from payment.models import OrderPayment, PaymentRefund, PaymentStatusChoices
from payment.refunds import request_refund, record_external_refund
from payment.services import build_receipt_item

from .models import (
    FulfillmentUnit,
    FulfillmentEvent,
    FulfillmentUnitStatusChoices as S,
)
from .services import set_unit_status


CUSTOMER_RETURN_STATUSES = {
    S.ISSUED,
    S.RETURN_REQUESTED,
    S.RETURN_IN_TRANSIT,
    S.RETURN_PENDING,
    S.RETURNED,
    S.RETURN_WAIVED,
}
RETURN_GOODS_CHOICES = (
    ('keep', 'Открыть возврат / оставить текущее состояние'),
    ('shipped', 'Клиент отправил товар обратно'),
    ('received', 'Товар фактически получен нами'),
    ('waived', 'Товар можно не возвращать — остаётся клиенту'),
)


def allocate_refund(units, amount):
    """Распределяет целые рубли пропорционально невозвращённой стоимости выбранных единиц"""
    remaining = [unit.retail_amount - unit.customer_refunded_amount for unit in units]
    total = sum(remaining)
    if type(amount) is not int or amount <= 0 or amount > total:
        raise ValidationError('Укажите положительную сумму не больше невозвращённой стоимости товаров')
    amounts = [amount * value // total for value in remaining]
    # Остаток от округления получают единицы с наибольшей дробной частью
    order = sorted(range(len(units)), key=lambda i: amount * remaining[i] % total, reverse=True)
    for index in order[: amount - sum(amounts)]:
        amounts[index] += 1
    return {str(unit.pk): value for unit, value in zip(units, amounts, strict=True)}


def build_return_receipt(units, amounts):
    receipt = []
    for unit in units:
        if amounts[str(unit.pk)]:
            row = build_receipt_item(unit)
            row['amount']['value'] = f'{amounts[str(unit.pk)]}.00'
            receipt.append(row)
    return receipt


def update_return_goods(unit, *, state, user, reason_type, comment, tracking_number, shipped_at):
    """Обновляет физический возврат, не смешивая отправку с фактической приёмкой"""
    unit.return_reason_type = reason_type
    unit.comment = comment
    unit.save(update_fields=['return_reason_type', 'comment', 'updated_at'])
    FulfillmentEvent.objects.create(
        unit=unit,
        event_type='comment',
        created_by=user,
        comment=f'{comment}. {dict(RETURN_GOODS_CHOICES)[state]}. Обратный трек: {tracking_number or "—"}',
    )
    if unit.status == S.ISSUED:
        set_unit_status(unit=unit, status=S.RETURN_REQUESTED, user=user, comment=comment)
    if state == 'keep':
        return
    target = {
        'shipped': S.RETURN_IN_TRANSIT,
        'received': S.RETURN_PENDING,
        'waived': S.RETURN_WAIVED,
    }[state]
    if state == 'shipped':
        if not tracking_number.strip() or not shipped_at or shipped_at > timezone.now():
            raise ValidationError('Укажите обратный трек и дату отправки не в будущем')
        unit.return_tracking_number = tracking_number
        unit.return_shipped_at = shipped_at
        unit.save(update_fields=['return_tracking_number', 'return_shipped_at', 'updated_at'])
    set_unit_status(unit=unit, status=target, user=user, comment=comment)


def get_return_payment(order, payment, request_key, unit_ids, amount):
    """Блокирует исходный платёж и распознаёт повтор того же поручения"""
    if payment is None:
        raise ValidationError('Выберите платёж')
    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.order_id != order.pk:
        raise ValidationError('Платёж относится к другому заказу')
    existing = PaymentRefund.objects.filter(payment=payment, request_key=request_key).first()
    if existing:
        if set(existing.unit_ids) != set(unit_ids) or existing.amount != amount:
            raise ValidationError('Повтор операции содержит другие позиции или сумму')
    elif payment.status not in {PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED}:
        raise ValidationError('Выберите оплаченный платёж')
    return payment, existing


@transaction.atomic
def process_customer_return(
    *,
    order,
    unit_ids,
    user,
    state,
    reason_type,
    comment,
    tracking_number='',
    shipped_at=None,
    money_action='none',
    payment=None,
    amount=None,
    occurred_at=None,
    reference='',
    account=None,
    request_key,
):
    """Атомарно оформляет выбранные товары и отдельное движение денег с защитой от повтора"""
    if not user.is_superuser:
        raise PermissionDenied('Возврат оформляет только суперпользователь')
    if state not in dict(RETURN_GOODS_CHOICES):
        raise ValidationError('Неизвестное состояние товара')
    choices = dict(FulfillmentUnit._meta.get_field('return_reason_type').choices)
    if reason_type not in choices or not comment.strip():
        raise ValidationError('Укажите тип и причину возврата')
    if money_action not in {'none', 'external', 'yookassa'}:
        raise ValidationError('Неизвестное действие с деньгами')
    if money_action != 'none':
        payment, existing = get_return_payment(order, payment, request_key, unit_ids, amount)
        if existing:
            return existing
    units = list(
        FulfillmentUnit.objects.select_for_update(of=('self',))
        .filter(
            order=order,
            pk__in=unit_ids,
        )
        .select_related('order', 'order_item', 'product')
        .order_by('pk')
    )
    if not units or len(units) != len(set(unit_ids)):
        raise ValidationError('Выберите товары только из этого заказа')
    if any(unit.status not in CUSTOMER_RETURN_STATUSES for unit in units):
        raise ValidationError('Оформить возврат можно только по выданным или уже возвращаемым товарам')
    for unit in units:
        update_return_goods(
            unit,
            state=state,
            user=user,
            reason_type=reason_type,
            comment=comment,
            tracking_number=tracking_number,
            shipped_at=shipped_at,
        )
    if money_action == 'none':
        return None
    amounts = allocate_refund(units, amount)
    money_units = units
    if money_action == 'external':
        if account is None:
            raise ValidationError('Выберите счёт, с которого фактически вернули деньги')
        refund = record_external_refund(
            payment,
            units=money_units,
            amounts=amounts,
            request_key=request_key,
            user=user,
            occurred_at=occurred_at,
            reference=reference,
            comment=comment,
            account=account,
        )
    else:
        refund = request_refund(
            payment,
            units=money_units,
            receipt_items=build_return_receipt(money_units, amounts),
            amount=amount,
            request_key=request_key,
            unit_amounts=amounts,
            recorded_by=user,
            comment=comment,
        )
    for unit in money_units:
        FulfillmentEvent.objects.create(
            unit=unit,
            event_type='comment',
            created_by=user,
            comment=f'Возврат денег #{refund.pk}: {amounts[str(unit.pk)]} руб. '
            + ('Зафиксирован внешний возврат' if money_action == 'external' else 'Передан в ЮKassa'),
        )
    return refund
