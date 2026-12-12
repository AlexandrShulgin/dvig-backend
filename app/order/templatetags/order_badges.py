"""Шаблонные теги для бейджей статуса заказа в палитре Unfold"""

from django import template

from order.status import ORDER_STATUS_VARIANTS


register = template.Library()


@register.inclusion_tag('unfold/helpers/label.html')
def order_status_badge(order):
    """Рендерит бейдж статуса заказа цветами Unfold из единого маппинга.

    Цвет берётся из order.status.ORDER_STATUS_VARIANTS — того же источника, что и
    @display(label=...) в админке, поэтому статус и его цвет не дублируются в HTML.
    """

    return {
        'text': order.get_status_display(),
        'variant': ORDER_STATUS_VARIANTS.get(order.status, 'info'),
    }
