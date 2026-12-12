"""Шаблонные теги для бейджей статуса единицы выполнения в палитре Unfold"""

from django import template

from fulfillment.services import STATUS_VARIANTS


register = template.Library()


@register.inclusion_tag('unfold/helpers/label.html')
def fulfillment_status_badge(unit):
    """Рендерит бейдж статуса единицы выполнения цветами Unfold из единого маппинга.

    Цвет берётся из fulfillment.services.STATUS_VARIANTS — того же источника, что и
    @display(label=...) в админке, поэтому статус и его цвет не дублируются в HTML.
    """

    return {
        'text': unit.get_status_display(),
        'variant': STATUS_VARIANTS.get(unit.status, 'info'),
    }
