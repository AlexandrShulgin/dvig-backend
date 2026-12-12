from logging import getLogger

from django import template
from django.utils.html import format_html
from django.templatetags.static import static


register = template.Library()
logger = getLogger(__name__)


@register.simple_tag
def instruction_image(filename, alt):
    """Показывает иллюстрацию инструкции или заглушку при устаревшем manifest"""

    path = f'admin/instructions_for_pvz_managers/{filename}'
    try:
        url = static(path)
    except ValueError as error:
        if not str(error).startswith('Missing staticfiles manifest entry for '):
            raise
        logger.warning('Иллюстрация инструкции отсутствует в manifest статики: %s', path)
        return format_html('<p class="text-sm text-base-500">Иллюстрация временно недоступна: {}</p>', alt)
    return format_html('<img src="{}" alt="{}">', url, alt)
