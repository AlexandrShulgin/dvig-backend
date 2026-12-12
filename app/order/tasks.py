import logging

from celery import shared_task


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def send_ready_for_pickup_sms_task(order_id: int) -> None:
    """Отправляет SMS получателю, если заказ всё ещё готов к выдаче"""

    from constance import config

    from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
    from project.adapters import normalize_phone
    from project.sms_backends import send_sms_message
    from project.sms_templates import validate_pickup_sms_template

    order = Order.objects.select_related('customer', 'store', 'network_pickup_point').filter(pk=order_id).first()
    if not order or order.status != OrderStatusChoices.READY_FOR_PICKUP:
        return
    if order.delivery_method == DeliveryTypeChoices.PICKUP_POINT:
        enabled, template, point = config.SMS_STORE_READY_ENABLED, config.SMS_STORE_READY_TEMPLATE, order.store
    elif order.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT:
        enabled, template, point = (
            config.SMS_PICKUP_READY_ENABLED,
            config.SMS_PICKUP_READY_TEMPLATE,
            order.network_pickup_point,
        )
    else:
        return
    if not enabled:
        return
    phone = normalize_phone(order.recipient_phone or str(order.customer.phone or ''))
    if not phone or not point or not point.address:
        logger.warning('Не отправлено SMS о готовности заказа %s: нет телефона или адреса', order_id)
        return
    try:
        validate_pickup_sms_template(template)
        text = template.replace('{order_number}', str(order.number)).replace('{address}', point.address)
        if not send_sms_message(phone=phone, text=text):
            logger.warning('Не отправлено SMS о готовности заказа %s', order_id)
    except Exception:
        logger.exception('Ошибка отправки SMS о готовности заказа %s', order_id)


@shared_task
def expire_order_reservations_task():
    """Освобождает просроченные онлайн-резервы после сверки незавершённых платежей"""
    from django.db import transaction
    from django.utils import timezone
    from django.db.models import Exists, OuterRef

    from order.models import Order
    from order.services import cancel_order
    from payment.models import OrderPayment

    active_payments = OrderPayment.objects.filter(order_id=OuterRef('pk')).exclude(status='canceled')
    ids = list(
        Order.objects.filter(
            requires_online_payment=True,
            status='new',
            reservation_expires_at__lte=timezone.now(),
        )
        .filter(~Exists(active_payments))
        .order_by('reservation_expires_at', 'pk')
        .values_list('pk', flat=True)[:100]
    )
    for pk in ids:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=pk)
            if (
                order.status != 'new'
                or not order.requires_online_payment
                or not order.reservation_expires_at
                or order.reservation_expires_at > timezone.now()
            ):
                continue
            if OrderPayment.objects.filter(order=order).exclude(status='canceled').exists():
                continue
            cancel_order(order, reason='Истёк срок резерва неоплаченного заказа')


@shared_task(ignore_result=True)
def send_order_email_task(recipient: str, subject: str, body: str) -> None:
    """Отправляет email-уведомление о событии заказа"""

    from django.conf import settings
    from django.core.mail import send_mail

    send_mail(
        subject=subject,
        message=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[recipient],
    )
