import hmac
import json

from django.core.exceptions import RequestDataTooBig


class WebhookPayloadError(ValueError):
    """Некорректный JSON webhook-запроса"""


def has_webhook_secret(request, *, header: str, expected: str) -> bool:
    """Проверяем непустой секрет webhook со сравнением за постоянное время"""
    provided = request.headers.get(header, '')
    return bool(expected and provided) and hmac.compare_digest(provided.encode(), expected.encode())


def parse_webhook_payload(request, *, max_bytes: int = 1_048_576) -> dict:
    """Принимаем только JSON-объект ограниченного размера"""
    try:
        body = request.body
        if len(body) > max_bytes:
            raise WebhookPayloadError('Webhook payload is too large')
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError, RequestDataTooBig) as error:
        raise WebhookPayloadError('Invalid webhook payload') from error
    if not isinstance(payload, dict):
        raise WebhookPayloadError('Webhook payload must be an object')
    return payload
