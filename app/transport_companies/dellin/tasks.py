from datetime import datetime

from django.utils import timezone
from django.core.cache import cache

from httpx import HTTPError
from celery import shared_task

from common.locks import with_redis_lock
from transport_companies.dellin.services import get_dellin_order_statuses


@shared_task
def sync_dellin_pickup_points_task():
    """Обновляет терминалы без параллельного запуска синхронизации"""
    from constance import config

    from common.locks import redis_lock
    from transport_companies.dellin.services import sync_dellin_pickup_points

    if not config.DELLIN_APPKEY:
        return {'skipped': 'DELLIN_APPKEY не задан'}
    with redis_lock('dellin:pickup-sync', timeout=60 * 30):
        return sync_dellin_pickup_points()


@shared_task
@with_redis_lock('dellin:delivery-inspection', timeout=60 * 30)
def inspect_dellin_delivery_statuses_task(limit: int = 20) -> list[dict]:
    """Сверяет статусы «Деловых линий» и завершает фактически выданные заказы"""

    from order.models import Order, OrderStatusChoices
    from order.services import OrderTransitionError, complete_carrier_delivery

    orders = Order.objects.filter(
        status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        transport_company_code='dellin',
    )
    if not 1 <= limit <= 40:
        raise ValueError('Размер страницы должен быть от 1 до 40')
    orders = orders.exclude(tracking_number__isnull=True).exclude(tracking_number='').order_by('pk')
    cursor = cache.get('dellin:inspection-cursor', 0)
    page = list(orders.filter(pk__gt=cursor)[:limit])
    if not page:
        page = list(orders[:limit])
    results = []
    for order in page:
        try:
            data = get_dellin_order_statuses(order.tracking_number)
            status = next(
                (
                    item
                    for item in data['statuses']
                    if item.get('code') == 'COMPLETED' and item.get('category') == 'EXECUTIONS'
                ),
                {},
            )
            set_time = status.get('setTime')
            if set_time:
                completed_at = datetime.fromisoformat(set_time)
                if timezone.is_naive(completed_at):
                    completed_at = timezone.make_aware(completed_at)
                complete_carrier_delivery(order, user=None, completed_at=completed_at)
            results.append(
                {
                    'order_id': order.pk,
                    'tracking_number': order.tracking_number,
                    'status': status.get('code'),
                    'status_name': status.get('name'),
                    'set_time': set_time,
                }
            )
        except (HTTPError, OrderTransitionError, AttributeError, TypeError, ValueError) as exc:
            results.append({'order_id': order.pk, 'tracking_number': order.tracking_number, 'error': str(exc)})
    if page:
        cache.set('dellin:inspection-cursor', page[-1].pk, timeout=60 * 60 * 24)
    return results
