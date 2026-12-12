from datetime import datetime

from django.utils import timezone

from celery import shared_task
from celery.utils.log import get_task_logger

from common.locks import redis_lock, LockNotAcquiredError
from transport_companies.cdek.services import get_cdek_order_info, sync_cdek_pickup_points, sync_cdek_reference_data
from transport_companies.cdek.exceptions import CDEKError


logger = get_task_logger(__name__)


@shared_task
def create_cdek_shipment_task(order_id):
    from order.models import Order

    from .services import create_cdek_order

    try:
        create_cdek_order(Order.objects.get(pk=order_id))
    except CDEKError, LockNotAcquiredError:
        logger.exception('CDEK shipment for order %s requires review before retry', order_id)


@shared_task
def inspect_cdek_delivery_statuses_task(limit: int = 50) -> list[dict]:
    """Сверяет статусы CDEK и завершает фактически врученные заказы"""

    from django.core.cache import cache

    from order.models import Order, OrderStatusChoices
    from order.services import OrderTransitionError, complete_carrier_delivery

    orders = Order.objects.filter(
        status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        transport_company_code='cdek',
    )
    orders = orders.exclude(tracking_number__isnull=True).exclude(tracking_number='').order_by('pk')
    cursor = cache.get('cdek:inspection-cursor', 0)
    page = list(orders.filter(pk__gt=cursor)[:limit])
    if not page:
        page = list(orders[:limit])
    results = []
    for order in page:
        try:
            info = get_cdek_order_info(order.tracking_number)
            if info['status'] == 'DELIVERED':
                completed_at = datetime.fromisoformat(info['status_datetime'])
                if timezone.is_naive(completed_at):
                    completed_at = timezone.make_aware(completed_at)
                complete_carrier_delivery(order, user=None, completed_at=completed_at)
            results.append({'order_id': order.pk, 'tracking_number': order.tracking_number, **info})
        except (CDEKError, OrderTransitionError, TypeError, ValueError) as exc:
            results.append({'order_id': order.pk, 'tracking_number': order.tracking_number, 'error': str(exc)})
    if page:
        cache.set('cdek:inspection-cursor', page[-1].pk, timeout=60 * 60 * 24)
    return results


@shared_task(
    ignore_result=True,
    autoretry_for=(CDEKError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def sync_cdek_reference_data_task() -> None:
    """Ежедневно обновляет страны, регионы, города и ПВЗ CDEK"""

    try:
        with redis_lock('cdek:reference-sync', timeout=60 * 60 * 6):
            stats = sync_cdek_reference_data()
    except LockNotAcquiredError:
        logger.info('Синхронизация CDEK уже выполняется')
        return

    logger.info('Полная синхронизация CDEK завершена: %s', stats)


@shared_task(
    ignore_result=True,
    autoretry_for=(CDEKError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def sync_cdek_city_pickup_points_task(cdek_city_code: int) -> None:
    """Обновляет ПВЗ одного города по ручному запуску из admin"""

    try:
        with redis_lock('cdek:reference-sync', timeout=60 * 60):
            count = sync_cdek_pickup_points(cdek_city_code)
    except LockNotAcquiredError:
        logger.info('Синхронизация ПВЗ CDEK для города %s уже выполняется', cdek_city_code)
        return

    logger.info('ПВЗ CDEK для города %s синхронизированы: %s', cdek_city_code, count)
