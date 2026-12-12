from django.http import Http404, HttpResponseGone
from django.db.models import F
from django.shortcuts import redirect

from .models import ShortLink


def redirect_view(request, key: str):  # noqa: ARG001
    try:
        link = ShortLink.objects.get(key=key)
    except ShortLink.DoesNotExist:
        raise Http404 from None

    if link.is_expired:
        raise HttpResponseGone

    ShortLink.objects.filter(pk=link.pk).update(hits=F('hits') + 1)

    # TODO: Доработать и в будущем сделать моментальный редирект на разрешенные домены
    # и страницу "подтверждения" на неразрешенные

    return redirect(link.url)
