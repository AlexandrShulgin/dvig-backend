import logging

import hashlib

from decimal import Decimal
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.db.models import Sum
from django.core.exceptions import ValidationError

from common.locks import redis_lock

from .base import get_payment_provider, PaymentProviderError
from .models import OrderPayment, PaymentRefund, PaymentStatusChoices


logger = logging.getLogger(__name__)


@transaction.atomic
def request_refund(
    payment, *, units, receipt_items, amount, request_key=None, unit_amounts=None, recorded_by=None, comment=''
):
    """Резервирует сумму и единицы возврата до обращения к провайдеру"""
    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    unit_ids = sorted({unit.pk for unit in units})
    from fulfillment.models import FulfillmentUnit

    units = list(FulfillmentUnit.objects.select_for_update().filter(pk__in=unit_ids))
    if len(units) != len(unit_ids):
        raise ValidationError('Часть единиц возврата не найдена')
    key = request_key or hashlib.sha256(','.join(map(str, unit_ids)).encode()).hexdigest()
    while existing := PaymentRefund.objects.filter(payment=payment, request_key=key).first():
        if existing.status != 'canceled' or not existing.provider_refund_id:
            return existing
        key = hashlib.sha256(f'{key}:retry:{existing.pk}'.encode()).hexdigest()
    if not payment.provider_payment_id or payment.provider != 'yookassa':
        raise ValidationError('Для возврата нужен подтверждённый платёж ЮKassa')
    if any(unit.order_id != payment.order_id or (not unit_amounts and unit.customer_refunded_amount) for unit in units):
        raise ValidationError('Единицы принадлежат другому заказу или уже оплачены возвратом')
    validate_refund_units(payment, units, unit_amounts)
    if unit_amounts is not None and sum(unit_amounts.values()) > amount:
        raise ValidationError('Суммы по товарам превышают общую сумму возврата')
    pending = payment.refunds.filter(status__in=('pending', 'review'))
    reserved = pending.aggregate(total=Sum('amount'))['total'] or 0
    if amount <= 0 or amount > payment.paid_amount - payment.refunded_amount - reserved:
        raise ValidationError('Сумма возврата превышает доступный остаток платежа')
    receipt_total = sum(Decimal(row['amount']['value']) * Decimal(row['quantity']) for row in receipt_items)
    if receipt_total != Decimal(amount):
        raise ValidationError('Сумма чека возврата не совпадает с суммой операции')
    refund = PaymentRefund.objects.create(
        payment=payment,
        request_key=key,
        amount=amount,
        receipt_items=receipt_items,
        unit_ids=unit_ids,
        unit_amounts=unit_amounts or {},
        recorded_by=recorded_by,
        comment=comment,
    )
    from .tasks import process_refund_task

    transaction.on_commit(lambda: process_refund_task.delay(refund.pk), robust=True)
    return refund


def validate_refund_units(payment, units, amounts):
    """Проверяет принадлежность единиц, остаток стоимости и незавершённые возвраты"""
    ids = {unit.pk for unit in units}
    pending = PaymentRefund.objects.filter(payment__order_id=payment.order_id, status__in=('pending', 'review'))
    if any(ids & set(pending_ids) for pending_ids in pending.values_list('unit_ids', flat=True)):
        raise ValidationError('Возврат этих единиц уже обрабатывается')
    if amounts is not None and set(amounts) != {str(pk) for pk in ids}:
        raise ValidationError('Суммы возврата должны соответствовать выбранным единицам')
    for unit in units:
        if unit.order_id != payment.order_id:
            raise ValidationError('Товар относится к другому заказу')
        if amounts is not None:
            value = amounts[str(unit.pk)]
            if type(value) is not int or not 0 <= value <= unit.retail_amount - unit.customer_refunded_amount:
                raise ValidationError('Сумма по товару превышает невозвращённую стоимость')


@transaction.atomic
def record_external_refund(payment, *, units, amounts, request_key, user, occurred_at, reference, comment, account):
    """Фиксирует уже выполненный внешний возврат без обращения к платёжному провайдеру"""
    from fulfillment.models import FulfillmentUnit

    from .models import PaymentProviderChoices

    if not user.is_superuser:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.provider == PaymentProviderChoices.YOOKASSA:
        raise ValidationError('Возврат ЮKassa подтверждается только провайдером')
    units = list(FulfillmentUnit.objects.select_for_update().filter(pk__in=[unit.pk for unit in units]).order_by('pk'))
    amount = sum(amounts.values())
    existing = payment.refunds.filter(request_key=request_key).first()
    if existing:
        if existing.unit_amounts != amounts or existing.amount != amount:
            raise ValidationError('Повтор операции содержит другие позиции или сумму')
        return existing
    if not reference.strip() or not comment.strip() or not occurred_at or occurred_at > timezone.now():
        raise ValidationError('Укажите подтверждение, причину и фактическую дату возврата не в будущем')
    if payment.paid_at and occurred_at < payment.paid_at:
        raise ValidationError('Дата возврата не может быть раньше даты оплаты')
    if account is None:
        raise ValidationError('Укажите счёт фактического списания')
    if payment.refunds.filter(external_reference=reference.strip()).exists():
        raise ValidationError('Возврат с этим подтверждением уже зафиксирован для платежа')
    if payment.status not in {PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED}:
        raise ValidationError('Выберите оплаченный платёж')
    validate_refund_units(payment, units, amounts)
    reserved = payment.refunds.filter(status__in=('pending', 'review')).aggregate(total=Sum('amount'))['total'] or 0
    if amount <= 0 or amount > payment.paid_amount - payment.refunded_amount - reserved:
        raise ValidationError('Сумма возврата превышает доступный остаток платежа')
    refund = PaymentRefund.objects.create(
        payment=payment,
        request_key=request_key,
        amount=amount,
        unit_ids=[unit.pk for unit in units],
        unit_amounts=amounts,
        recorded_by=user,
        occurred_at=occurred_at,
        external_reference=reference.strip(),
        comment=comment,
    )
    from .base import ProviderRefundResult

    apply_refund_result(refund.pk, ProviderRefundResult('', 'succeeded'), account=account)
    refund.refresh_from_db()
    return refund


def process_refund(refund_id):
    """Повторяет сохранённый запрос вне транзакции и учитывает только завершённый возврат"""
    from django.db import connection

    if connection.in_atomic_block:
        raise RuntimeError('Возврат провайдеру нельзя выполнять внутри транзакции')
    with redis_lock(f'payment:refund:{refund_id}', timeout=120):
        refund = PaymentRefund.objects.select_related('payment__order__customer').get(pk=refund_id)
        if refund.status != 'pending':
            return
        provider = get_payment_provider(refund.payment.provider)
        try:
            if refund.provider_refund_id:
                result = provider.fetch_refund(refund.provider_refund_id)
            else:
                if refund.first_attempt_at and refund.first_attempt_at < timezone.now() - timedelta(hours=23):
                    PaymentRefund.objects.filter(pk=refund.pk).update(
                        status='review', last_error='Истёк срок безопасного повтора; нужна сверка у провайдера'
                    )
                    logger.error('Refund %s requires provider reconciliation', refund.pk)
                    return
                if not refund.first_attempt_at:
                    PaymentRefund.objects.filter(pk=refund.pk).update(first_attempt_at=timezone.now())
                refund.payment.refund_idempotency_key = f'dvig-refund-{refund.pk}'
                result = provider.create_refund(
                    refund.payment, refund_amount=refund.amount, receipt_items=refund.receipt_items
                )
        except PaymentProviderError as error:
            PaymentRefund.objects.filter(pk=refund.pk).update(last_error=str(error), updated_at=timezone.now())
            raise
        try:
            apply_refund_result(refund.pk, result)
        except PaymentProviderError as error:
            PaymentRefund.objects.filter(pk=refund.pk).update(status='review', last_error=str(error))
            raise


@transaction.atomic
def apply_refund_result(refund_id, result, *, account=None):
    """Фиксирует подтверждение возврата и связанные суммы ровно один раз"""
    payment_id = PaymentRefund.objects.values_list('payment_id', flat=True).get(pk=refund_id)
    payment = OrderPayment.objects.select_for_update().get(pk=payment_id)
    refund = PaymentRefund.objects.select_for_update().get(pk=refund_id)
    if refund.status == 'succeeded':
        return
    if result.provider_payment_id is not None and result.provider_payment_id != payment.provider_payment_id:
        raise PaymentProviderError('Возврат принадлежит другому платежу')
    if result.amount is not None and result.amount != refund.amount:
        raise PaymentProviderError('Сумма возврата провайдера не совпадает с поручением')
    if result.status not in ('pending', 'succeeded', 'canceled'):
        raise PaymentProviderError('Неизвестный статус возврата провайдера')
    refund.provider_refund_id = result.provider_refund_id
    refund.status = result.status
    refund.last_error = ''
    refund.save(update_fields=['provider_refund_id', 'status', 'last_error', 'updated_at'])
    if result.status != 'succeeded':
        return
    payment.refunded_amount += refund.amount
    if payment.refunded_amount > payment.paid_amount:
        raise ValidationError('Провайдер подтвердил возврат сверх оплаты')
    refund.occurred_at = refund.occurred_at or timezone.now()
    refund.save(update_fields=['occurred_at', 'updated_at'])
    payment.refunded_at = max(filter(None, [payment.refunded_at, refund.occurred_at]))
    payment.status = (
        PaymentStatusChoices.REFUNDED
        if payment.refunded_amount == payment.paid_amount
        else PaymentStatusChoices.PARTIALLY_REFUNDED
    )
    payment.save(update_fields=['refunded_amount', 'refunded_at', 'status', 'updated_at'])
    from fulfillment.models import FulfillmentUnit

    from .services import _mark_units_refunded

    units = list(FulfillmentUnit.objects.select_for_update().filter(pk__in=refund.unit_ids))
    _mark_units_refunded(
        units,
        payment,
        amounts=refund.unit_amounts,
        occurred_at=refund.occurred_at,
        user=refund.recorded_by,
    )
    from finance.services import record_payment_refund_expense

    operation = record_payment_refund_expense(refund, account=account)
    if operation:
        refund.finance_operation = operation
        refund.save(update_fields=['finance_operation', 'updated_at'])
