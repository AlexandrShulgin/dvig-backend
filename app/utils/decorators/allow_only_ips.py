import logging

from functools import wraps

from django.core.exceptions import PermissionDenied


logger = logging.getLogger(__name__)


def allow_only_ips(allowed_ips: list[str]):
    """
    Декоратор для ограничения доступа по IP-адресу
    Аргументы:
        allowed_ips (list): список строк с IP-адресами, которым разрешён доступ
    """

    if not allowed_ips or not isinstance(allowed_ips, list):
        raise Exception('Where is allowed_ips, Kowalski?')

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if request.client_ip and request.client_ip not in allowed_ips:
                logger.warning(
                    msg=f'Request from an unauthorized IP for {request.path}', extra={'ip': request.client_ip}
                )
                raise PermissionDenied(f'Access denied from your IP: {request.client_ip}')
            return view_func(request, *args, **kwargs)

        return _wrapped_view

    return decorator
