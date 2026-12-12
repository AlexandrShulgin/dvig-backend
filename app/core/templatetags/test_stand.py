from django import template
from django.http import HttpRequest


register = template.Library()


@register.simple_tag
def is_test_stand(request: HttpRequest | None) -> bool:
    if not request:
        return False
    return request.get_host().partition(':')[0].lower().removesuffix('.') != 'dvig.ru'
