from socket import gaierror, getaddrinfo, SOCK_STREAM

from django.conf import settings
from django.http import HttpRequest

from ninja.throttling import (
    AnonRateThrottle as ScopedAnonRateThrottle,
    AuthRateThrottle,
    SimpleRateThrottle,
)
from ninja_extra.throttling import AnonRateThrottle, UserRateThrottle


def _is_frontend_service_request(request: HttpRequest) -> bool:
    if request.headers.get('X-DVIG-Client') != 'dvig-frontend' or request.headers.get('Host') != 'django-web:8000':
        return False

    if not hasattr(request, '_dvig_frontend_service'):
        try:
            frontend_addresses = getaddrinfo('frontend', None, type=SOCK_STREAM)
        except gaierror:
            frontend_addresses = []
        # REMOTE_ADDR содержит адрес прямого соединения, без доверия к X-Forwarded-For.
        peer = request.META.get('REMOTE_ADDR')
        request._dvig_frontend_service = any(str(address[4][0]) == peer for address in frontend_addresses)
    return request._dvig_frontend_service


class _ServiceAwareThrottle(SimpleRateThrottle):
    def get_cache_key(self, request: HttpRequest) -> str | None:
        if _is_frontend_service_request(request):
            return None
        return super().get_cache_key(request)


class ServiceScopedAnonRateThrottle(_ServiceAwareThrottle, ScopedAnonRateThrottle):
    pass


class ServiceAuthRateThrottle(_ServiceAwareThrottle, AuthRateThrottle):
    pass


class _ServiceAnonRateThrottle(_ServiceAwareThrottle, AnonRateThrottle):
    pass


class _ServiceUserRateThrottle(_ServiceAwareThrottle, UserRateThrottle):
    pass


def get_api_throttles() -> list[SimpleRateThrottle]:
    """Возвращает общие лимиты API с исключением для прямых запросов сервиса frontend"""
    if settings.LOAD_TEST_MODE or settings.TESTING:
        return []
    return [_ServiceAnonRateThrottle('10/s'), _ServiceUserRateThrottle('20/s')]
