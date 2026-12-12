"""Единый источник цветовых вариантов статусов заказа.

Используется и в админке (@display(label=...) в order/admin.py), и в шаблонном теге
order_status_badge, чтобы маппинг «статус → цвет Unfold» жил в одном месте и не
дублировался в HTML-шаблонах.

Значения — семантические цвета Unfold: info, primary, success, warning, danger.
"""

from order.models import OrderStatusChoices


ORDER_STATUS_VARIANTS = {
    OrderStatusChoices.NEW: 'info',
    OrderStatusChoices.CONFIRMED: 'primary',
    OrderStatusChoices.ASSEMBLING: 'warning',
    OrderStatusChoices.AWAITING_ASSEMBLY: 'warning',
    OrderStatusChoices.READY_FOR_PICKUP: 'primary',
    OrderStatusChoices.READY_TO_SHIP: 'primary',
    OrderStatusChoices.TRANSFERRED_TO_DELIVERY: 'success',
    OrderStatusChoices.COMPLETED: 'success',
    OrderStatusChoices.CANCELED: 'danger',
}
