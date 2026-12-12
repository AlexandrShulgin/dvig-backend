"""Единый источник цветовых вариантов статуса платежа.

Используется и в админке (@display(label=...) в payment/admin.py и order/admin.py),
чтобы маппинг «статус оплаты → цвет Unfold» жил в одном месте.

Значения — семантические цвета Unfold: info, primary, success, warning, danger.
"""

from payment.models import PaymentStatusChoices


PAYMENT_STATUS_VARIANTS = {
    PaymentStatusChoices.CREATED: 'info',
    PaymentStatusChoices.PENDING: 'warning',
    PaymentStatusChoices.PAID: 'success',
    PaymentStatusChoices.PARTIALLY_REFUNDED: 'warning',
    PaymentStatusChoices.REFUNDED: 'primary',
    PaymentStatusChoices.CANCELED: 'danger',
}
