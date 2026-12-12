import logging

from django.db import connection, close_old_connections
from django.utils import timezone
from django.db.models import Exists, OuterRef

from celery import shared_task

from common.locks import LockNotAcquiredError

from .base import get_payment_provider, PaymentProviderError
from .models import OrderPayment, PaymentRefund


logger = logging.getLogger(__name__)


@shared_task
def process_refund_task(refund_id):
    from .refunds import process_refund

    try:
        process_refund(refund_id)
    except PaymentProviderError, LockNotAcquiredError:
        logger.exception('Refund %s will be retried by reconciliation', refund_id)


@shared_task
def reconcile_payments_task():
    """Сверяет открытые платежи и исполняет сохранённые поручения возврата"""
    from datetime import timedelta

    from common.locks import redis_lock

    from .services import (
        apply_provider_payment_state,
        PAYMENT_CREATION_RETRY_WINDOW,
        _apply_payment_creation_result,
        refund_yookassa_payments_for_canceled_order,
    )

    incomplete = (
        OrderPayment.objects.filter(
            provider='yookassa',
            status__in=('created', 'pending'),
            provider_payment_id='',
            updated_at__lt=timezone.now() - timedelta(minutes=2),
            creation_started_at__gte=timezone.now() - PAYMENT_CREATION_RETRY_WINDOW,
            creation_started_at__lte=timezone.now() - timedelta(minutes=2),
        )
        .exclude(
            creation_payload={},
        )
        .order_by('updated_at')[:100]
    )
    for payment in incomplete:
        try:
            with redis_lock(f'payment:create:{payment.pk}', timeout=120):
                try:
                    result = get_payment_provider(payment.provider).create_payment(payment)
                finally:
                    if not connection.in_atomic_block:
                        close_old_connections()
                _apply_payment_creation_result(payment=payment, result=result)
        except PaymentProviderError, LockNotAcquiredError:
            logger.exception('Payment %s creation recovery failed', payment.pk)

    payments = (
        OrderPayment.objects.filter(provider='yookassa', status__in=('pending', 'canceled'))
        .exclude(provider_payment_id='')
        .order_by('updated_at')[:100]
    )
    for payment in payments:
        try:
            try:
                state = get_payment_provider(payment.provider).fetch_payment(payment.provider_payment_id)
            finally:
                # Внешний запрос может пережить время жизни соединения с БД.
                if not connection.in_atomic_block:
                    close_old_connections()
            apply_provider_payment_state(state)
            OrderPayment.objects.filter(pk=payment.pk).update(updated_at=timezone.now())
        except PaymentProviderError:
            logger.exception('Payment %s reconciliation failed', payment.pk)
    for refund_id in (
        PaymentRefund.objects.filter(status='pending').order_by('updated_at').values_list('pk', flat=True)[:100]
    ):
        process_refund_task(refund_id)
    reserved_refunds = PaymentRefund.objects.filter(payment_id=OuterRef('pk'), status__in=('pending', 'review'))
    canceled_orders = (
        OrderPayment.objects.filter(
            order__status='canceled',
            provider='yookassa',
            status__in=('paid', 'partially_refunded'),
        )
        .filter(~Exists(reserved_refunds))
        .select_related('order')
        .order_by('pk')[:100]
    )
    for payment in canceled_orders:
        if not payment.refunds.filter(status__in=('pending', 'review')).exists():
            try:
                refund_yookassa_payments_for_canceled_order(payment.order)
            except Exception:
                logger.exception('Canceled order %s requires refund review', payment.order_id)
