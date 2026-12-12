from contextvars import ContextVar

from django.utils.deprecation import MiddlewareMixin

from ipware import get_client_ip


# Храним client_ip в контекстной переменной, чтобы лог-фильтр мог его читать
client_ip_ctx: ContextVar[str | None] = ContextVar('client_ip', default=None)


class ClientIPMiddleware(MiddlewareMixin):
    """
    Middleware для определения и сохранения IP-адреса клиента.
    Результат сохраняется в request.client_ip и в контекстную переменную для логов.
    """

    @staticmethod
    def process_request(request):
        client_ip, is_routable = get_client_ip(request)

        request.client_ip = client_ip
        request.client_ip_is_routable = is_routable

        client_ip_ctx.set(client_ip)

    @staticmethod
    def process_response(_, response):
        """Сбрасываем контекст после обработки запроса"""

        client_ip_ctx.set(None)

        return response
