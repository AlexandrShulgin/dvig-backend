from contextvars import ContextVar

from django.utils.deprecation import MiddlewareMixin

from uuid_utils import uuid7


# Храним request_id в контекстной переменной, чтобы лог-фильтр мог его читать
request_id_ctx: ContextVar[str | None] = ContextVar('request_id', default=None)


class RequestIDMiddleware(MiddlewareMixin):
    """Добавляет request_id в запрос/ответ и в контекст для логов."""

    header_name = 'X-Request-ID'

    def process_request(self, request):
        request_id: str = request.headers.get(self.header_name) or uuid7().hex
        request.request_id = request_id
        request.META[self.header_name] = request_id
        request_id_ctx.set(request_id)

    def process_response(self, request, response):
        """Сбрасываем контекст после обработки запроса"""

        request_id: str = getattr(request, 'request_id', None) or request.META.get(self.header_name)
        if request_id:
            response[self.header_name] = request_id

        request_id_ctx.set(None)

        return response
