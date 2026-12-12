from datetime import UTC, datetime

from httpx import HTTPError
from celery import shared_task

from transport_companies.nrg.services import get_nrg_waybill_states


@shared_task
def inspect_nrg_delivery_statuses_task(limit: int = 50) -> list[dict]:
    """Сверяет статусы ТК «Энергия» и завершает фактически выданные заказы"""

    from order.models import Order, OrderStatusChoices
    from order.services import OrderTransitionError, complete_carrier_delivery

    orders = Order.objects.filter(
        status=OrderStatusChoices.TRANSFERRED_TO_DELIVERY,
        transport_company_code='nrg',
    )
    orders = orders.exclude(tracking_number__isnull=True).exclude(tracking_number='').order_by('created_at')[:limit]
    results = []
    for order in orders:
        try:
            data = get_nrg_waybill_states(order.tracking_number)
            state = (data.get('states') or [{}])[0]
            issued = (state.get('stateInfo') or {}).get('issued') or {}
            issue_date = issued.get('issueDate')
            if state.get('title') == 'Выдана' and issue_date is not None:
                complete_carrier_delivery(order, user=None, completed_at=datetime.fromtimestamp(issue_date, tz=UTC))
            results.append(
                {
                    'order_id': order.pk,
                    'tracking_number': order.tracking_number,
                    'status': state.get('title'),
                    'issue_date': issue_date,
                }
            )
        except (HTTPError, OrderTransitionError, AttributeError, IndexError, TypeError, ValueError) as exc:
            results.append({'order_id': order.pk, 'tracking_number': order.tracking_number, 'error': str(exc)})
    return results
