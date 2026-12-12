import re

from functools import wraps

from django.http import HttpRequest, HttpResponseForbidden

from asgiref.sync import iscoroutinefunction


SEARCH_BOTS_RE = re.compile(
    pattern=r'\b('
    r'googlebot|'
    r'google-inspectiontool|'
    r'googleother|'
    r'adsbot-google|'
    r'mediapartners-google|'
    r'bingbot|'
    r'bingpreview|'
    r'yandexbot|'
    r'yandeximages|'
    r'yandexmobilebot|'
    r'duckduckbot|'
    r'baiduspider|'
    r'applebot|'
    r'petalbot|'
    r'slurp|'
    r'seznambot|'
    r'sogou|'
    r'exabot'
    r')\b',
    flags=re.IGNORECASE,
)

BOT_RE = re.compile(
    pattern='bot|crawler|spider|slurp|'
    r'google-inspectiontool|'
    r'bingpreview|'
    r'facebookexternalhit|'
    r'facebookcatalog|'
    r'twitterbot|'
    r'linkedinbot|'
    r'whatsapp|'
    r'telegrambot|'
    r'discordbot|'
    r'embedly|'
    r'quora link preview|'
    r'pinterest|'
    r'slackbot',
    flags=re.IGNORECASE,
)


def get_user_agent(request: HttpRequest) -> str:
    return request.headers.get('User-Agent', '')


def is_search_bot(request: HttpRequest) -> bool:
    return bool(SEARCH_BOTS_RE.search(get_user_agent(request)))


def is_bot(request: HttpRequest) -> bool:
    return bool(BOT_RE.search(get_user_agent(request)))


def search_bots_only(view_func):
    """Разрешает доступ только поисковым ботам и суперпользователям"""

    if iscoroutinefunction(view_func):

        @wraps(view_func)
        async def async_wrapper(request, *args, **kwargs):
            user = await request.auser()

            if not user.is_superuser and not is_search_bot(request):
                return HttpResponseForbidden()

            return await view_func(request, *args, **kwargs)

        return async_wrapper

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser and not is_search_bot(request):
            return HttpResponseForbidden()

        return view_func(request, *args, **kwargs)

    return wrapper


def deny_bots(view_func):
    """Запрещает доступ ботам, суперпользователей всегда пропускает"""

    if iscoroutinefunction(view_func):

        @wraps(view_func)
        async def async_wrapper(request, *args, **kwargs):
            user = await request.auser()

            if not user.is_superuser and is_bot(request):
                return HttpResponseForbidden()

            return await view_func(request, *args, **kwargs)

        return async_wrapper

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser and is_bot(request):
            return HttpResponseForbidden()

        return view_func(request, *args, **kwargs)

    return wrapper
