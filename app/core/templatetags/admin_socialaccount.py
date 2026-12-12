from django import template
from django.core.exceptions import ObjectDoesNotExist
from django.contrib.sites.models import Site

from allauth.socialaccount.models import SocialApp
from allauth.socialaccount.templatetags.socialaccount import provider_login_url


register = template.Library()


def _has_social_app(request, provider: str) -> bool:
    if request is None:
        return False

    try:
        site = Site.objects.get_current(request)
    except ObjectDoesNotExist:
        return False

    return SocialApp.objects.filter(provider=provider, sites=site).exists()


@register.simple_tag(takes_context=True)
def safe_provider_login_url(context, provider: str, **kwargs) -> str:
    request = context.get('request')
    if not _has_social_app(request, provider):
        return ''

    try:
        # provider_login_url падает, если SocialApp не привязан к текущему Site.
        return provider_login_url(context, provider, **kwargs)
    except ObjectDoesNotExist, SocialApp.DoesNotExist:
        return ''
