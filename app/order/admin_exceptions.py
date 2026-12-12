from django.urls import reverse
from django.db.models import F, OuterRef, Subquery
from django.shortcuts import render
from django.core.paginator import Paginator
from django.core.exceptions import PermissionDenied
from django.db.models.functions import Coalesce
from django.views.decorators.http import require_safe

from payment.models import OrderPayment, PaymentRefund, PaymentStatusChoices
from fulfillment.models import FulfillmentUnit, FulfillmentEvent, FulfillmentUnitStatusChoices

from .models import Order, OrderStatusChoices


QUEUES = {
    'paid': 'Оплачены, ожидают подтверждения',
    'carrier': 'Возвращаются от ТК',
    'refund': 'Возвраты денег на контроле',
}


def paid_orders():
    payments = (
        OrderPayment.objects.filter(order_id=OuterRef('pk'), is_active=True, status=PaymentStatusChoices.PAID)
        .annotate(paid_since=Coalesce('paid_at', 'created_at'))
        .order_by('paid_since', 'pk')
    )
    return (
        Order.objects.filter(is_active=True, status=OrderStatusChoices.NEW)
        .annotate(waiting_since=Subquery(payments.values('paid_since')[:1]))
        .filter(waiting_since__isnull=False)
        .values('pk', 'number', 'waiting_since')
    )


def carrier_returns():
    status = FulfillmentUnitStatusChoices.RETURNING_FROM_CARRIER
    events = FulfillmentEvent.objects.filter(unit_id=OuterRef('pk'), to_status=status).order_by('-created_at', '-pk')
    return (
        FulfillmentUnit.objects.filter(is_active=True, status=status, order_item__order__is_active=True)
        .annotate(waiting_since=Coalesce(Subquery(events.values('created_at')[:1]), 'updated_at'))
        .values('pk', 'order_item__order__number', 'unit_number', 'waiting_since')
    )


def open_refunds():
    return (
        PaymentRefund.objects.filter(status__in=('pending', 'review'))
        .annotate(waiting_since=F('created_at'))
        .values('pk', 'payment__order__number', 'status', 'amount', 'waiting_since')
    )


def queue_rows(queue):
    if queue == 'carrier':
        return carrier_returns(), 'Операции ПВЗ', 'Сверить местонахождение груза и принять его по факту поступления.'
    if queue == 'refund':
        return open_refunds(), 'Платежи', 'Сверить статус операции с платёжным провайдером.'
    return paid_orders(), 'Заказы', 'Проверить заказ и подтвердить его при готовности.'


def row_details(queue, row):
    if queue == 'carrier':
        return (
            row['order_item__order__number'],
            f'Единица №{row["unit_number"]}',
            'admin:fulfillment_fulfillmentunit_change',
        )
    if queue == 'refund':
        status = 'Нужна проверка' if row['status'] == 'review' else 'В обработке'
        return row['payment__order__number'], f'{status}, {row["amount"]} ₽', 'admin:payment_paymentrefund_change'
    return row['number'], 'Заказ в статусе «Новый»', 'admin:order_order_change'


@require_safe
def order_exception_queue(request, *, admin_site):
    if not request.user.is_superuser:
        raise PermissionDenied

    queue = request.GET.get('queue', 'paid')
    if queue not in QUEUES:
        queue = 'paid'

    queryset, responsible, next_step = queue_rows(queue)
    page = Paginator(queryset.order_by('waiting_since', 'pk'), 50).get_page(request.GET.get('page'))
    rows = []
    for row in page:
        number, detail, viewname = row_details(queue, row)
        rows.append(
            {
                'number': number,
                'detail': detail,
                'waiting_since': row['waiting_since'],
                'url': reverse(viewname, args=[row['pk']]),
            }
        )

    return render(
        request,
        'admin/order/exception_queue.html',
        {
            **admin_site.each_context(request),
            'title': 'Исключения по заказам',
            'queues': QUEUES,
            'queue': queue,
            'responsible': responsible,
            'next_step': next_step,
            'page': page,
            'rows': rows,
        },
    )
