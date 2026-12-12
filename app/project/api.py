import logging

import traceback

from django.conf import settings
from django.http import Http404
from django.core.exceptions import (
    ValidationError as DjangoValidationError,
    PermissionDenied,
)
from django.contrib.auth.decorators import user_passes_test

import orjson
import sentry_sdk

from common.exceptions import APIError
from project.throttling import get_api_throttles

from ninja import Router
from ninja_extra import NinjaExtraAPI
from ninja.errors import (
    HttpError,
    Throttled,
    ValidationError as NinjaValidationError,
    AuthorizationError,
    AuthenticationError,
)
from ninja.parser import Parser
from ninja.renderers import BaseRenderer
from ninja_jwt.controller import NinjaJWTDefaultController
from ninja_extra.controllers.base import ControllerBoundRouter


logger = logging.getLogger('api')


# Доступ к Swagger/Redoc документации API - только суперпользователям
superuser_required = user_passes_test(
    lambda user: user.is_active and user.is_superuser,
    login_url='admin:login',
)


DOCS_INTRO = """
Интерфейс для работы с маркетплейсом автозапчастей.

### Формат ошибок

Все ошибки API используют единый JSON-контракт:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Проверьте корректность заполнения полей",
    "details": null
  },
  "request_id": "019..."
}
```

- `code` — стабильный машинный код для обработки на фронте;
- `message` — текст для общего alert;
- `details` — дополнительные данные или ошибки конкретных полей;
- `request_id` — идентификатор запроса для поиска ошибки в логах.

### Полезные ссылки
- [Документация allauth](/_allauth/openapi.html)
- [WebSocket-протокол чатов](/api/chat/websocket-docs/)
"""


class ORJSONParser(Parser):
    def parse_body(self, request):
        return orjson.loads(request.body)


class ORJSONRenderer(BaseRenderer):
    media_type = 'application/json'

    def render(self, request, data, *, response_status):
        return orjson.dumps(data)


class DvigAPI(NinjaExtraAPI):
    def _get_bound_routers(self):
        routers = super()._get_bound_routers()
        for router in routers:
            # Ninja 1.8 читает template.webhooks при построении OpenAPI.
            # Контроллеры Ninja Extra 0.31.7 не регистрируют такие вебхуки.
            if isinstance(router, ControllerBoundRouter) and not hasattr(router, 'template'):
                router.template = Router()
        return routers


api = DvigAPI(
    title='ДВИГ.РУ API',
    version='1.0.0',
    description=DOCS_INTRO,
    app_name='dvig',
    urls_namespace='dvig',
    docs_decorator=superuser_required,
    parser=ORJSONParser(),
    renderer=ORJSONRenderer(),
    throttle=get_api_throttles(),
    # servers=[
    #     {'url': 'https://stag.example.com', 'description': 'Staging env'},
    #     {'url': 'https://prod.example.com', 'description': 'Production env'},
    # ]
)


@api.exception_handler(APIError)
@api.exception_handler(Exception)
def exception_handler(request, exc: Exception):
    """Фиксируем ошибки API в Sentry, поддержка кастомных сообщений и extra данных"""

    request_id = getattr(request, 'request_id', None)

    user_id = getattr(getattr(request, 'user', None), 'id', None)
    client_ip = getattr(request, 'client_ip', None)

    if isinstance(exc, APIError):
        status_code = exc.status_code
        message = exc.message
        code = exc.code
        details = exc.details
        extra_log = exc.extra
        log_level = 'error' if status_code >= 500 else 'warning'
        exc_info = status_code >= 500
    else:
        status_code, message, extra_log, log_level = 500, 'Internal server error', {}, 'error'
        code, details = 'internal_error', None
        exc_info = True

    logger_method = getattr(logger, log_level)
    logger_method(
        msg=f'{exc.__class__.__name__}: {message}',
        extra={
            'request': request,
            'path': request.path,
            'method': request.method,
            'user_id': user_id,
            'client_ip': client_ip,
            'request_id': request_id,
            **extra_log,
        },
        exc_info=(type(exc), exc, exc.__traceback__) if exc_info else None,
    )

    if not isinstance(exc, APIError) and settings.SENTRY_DSN and not settings.DEBUG:
        scope = sentry_sdk.Scope()
        scope.set_user({'id': user_id})
        scope.set_tag(key='client_ip', value=client_ip)
        scope.set_tag(key='request_id', value=request_id)
        sentry_sdk.capture_exception(exc, scope=scope)

    user = getattr(request, 'user', None)

    data = {
        'error': {
            'code': code,
            'message': message,
            'details': details,
        },
        'request_id': request_id,
    }

    # Показываем ошибки только в режиме разработки или суперпользователям
    if exc_info and (settings.DEBUG or (user and user.is_authenticated and user.is_active and user.is_superuser)):
        data['traceback'] = traceback.format_exc()

    return api.create_response(request, data=data, status=status_code)


def _error_response(request, *, status_code: int, code: str, message: str, details=None):
    return api.create_response(
        request,
        data={
            'error': {'code': code, 'message': message, 'details': details},
            'request_id': getattr(request, 'request_id', None),
        },
        status=status_code,
    )


ERROR_CODES_BY_STATUS = {
    400: 'bad_request',
    401: 'authentication_required',
    403: 'permission_denied',
    404: 'not_found',
    409: 'conflict',
    422: 'validation_error',
    429: 'rate_limit_exceeded',
}


@api.exception_handler(HttpError)
def http_error_handler(request, exc: HttpError):
    return _error_response(
        request,
        status_code=exc.status_code,
        code=ERROR_CODES_BY_STATUS.get(exc.status_code, 'http_error'),
        message=str(exc.message),
    )


@api.exception_handler(NinjaValidationError)
def ninja_validation_error_handler(request, exc: NinjaValidationError):
    errors = exc.errors() if callable(exc.errors) else exc.errors
    return _error_response(
        request,
        status_code=422,
        code='validation_error',
        message='Проверьте корректность заполнения полей',
        details=errors,
    )


@api.exception_handler(DjangoValidationError)
def django_validation_error_handler(request, exc: DjangoValidationError):
    details = exc.message_dict if hasattr(exc, 'message_dict') else {'non_field_errors': exc.messages}
    return _error_response(
        request,
        status_code=422,
        code='validation_error',
        message='Проверьте корректность заполнения полей',
        details=details,
    )


@api.exception_handler(AuthenticationError)
def authentication_error_handler(request, exc: AuthenticationError):
    return _error_response(
        request,
        status_code=401,
        code='authentication_required',
        message='Требуется авторизация',
    )


@api.exception_handler(AuthorizationError)
@api.exception_handler(PermissionDenied)
def permission_error_handler(request, exc):
    message = str(exc) or 'Недостаточно прав для выполнения операции'
    return _error_response(request, status_code=403, code='permission_denied', message=message)


@api.exception_handler(Http404)
def not_found_error_handler(request, exc: Http404):
    return _error_response(request, status_code=404, code='not_found', message=str(exc) or 'Объект не найден')


@api.exception_handler(Throttled)
def throttled_error_handler(request, exc: Throttled):
    wait = getattr(exc, 'wait', None)
    return _error_response(
        request,
        status_code=429,
        code='rate_limit_exceeded',
        message='Слишком много запросов. Попробуйте позже',
        details={'retry_after': wait} if wait is not None else None,
    )


api.register_controllers(NinjaJWTDefaultController)
api.auto_discover_controllers()
