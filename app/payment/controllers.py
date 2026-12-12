import logging

from ipaddress import ip_address, ip_network

from django.conf import settings
from django.core.exceptions import ValidationError
from django.views.decorators.csrf import csrf_exempt

import orjson

from order.models import Order

from . import services
from .base import get_payment_provider, PaymentProviderError, PaymentProviderNotConfiguredError
from .models import SavedCard, PaymentProviderChoices
from .schemas import SavedCardSchema, PaymentCreateInput, PaymentCreateOutput

from ninja_extra import route, api_controller
from ninja.errors import HttpError
from ninja.security import django_auth
from ninja.decorators import decorate_view


logger = logging.getLogger(__name__)


def _is_yookassa_webhook_source_allowed(request) -> bool:
    client_ip = getattr(request, 'client_ip', None)
    if not client_ip:
        return False

    try:
        address = ip_address(client_ip)
        return any(address in ip_network(cidr) for cidr in settings.YOOKASSA_WEBHOOK_ALLOWED_CIDRS)
    except ValueError:
        return False


@api_controller('payments', tags=['payments'])
class PaymentController:
    """Онлайн-оплата заказов"""

    @route.post(
        path='/orders/{int:order_id}/create',
        summary='Создать онлайн-платёж по заказу',
        response=PaymentCreateOutput,
        auth=django_auth,
    )
    def create_payment(self, request, order_id: int, data: PaymentCreateInput):
        """Создаёт платёж ЮKassa по заказу и возвращает ссылку на оплату.

        Редиректите пользователя на `confirmation_url`; после оплаты ЮKassa
        вернёт его на `return_url`. Статус подтверждается webhook'ом асинхронно —
        после возврата опрашивайте `GET orders/{id}` (payment.status: pending → paid;
        заказ при этом переходит в confirmed).

        Повторный вызов по неоплаченному заказу вернёт тот же открытый платёж.
        `save_payment_method=true` — сохранить карту для будущих оплат
        (требуется явное согласие пользователя, чекбокс).

        Ошибки: 400 — заказ отменён/уже оплачен; 503 — оплата не настроена;
        502 — ЮKassa недоступна, предложите повторить позже.
        """

        order = Order.objects.filter(pk=order_id, customer=request.user).first()
        if order is None:
            raise HttpError(status_code=404, message='Заказ не найден')

        try:
            payment, confirmation_url = services.create_payment_for_order(
                order=order,
                provider=PaymentProviderChoices.YOOKASSA,
                return_url=data.return_url,
                save_payment_method=data.save_payment_method,
            )
        except ValidationError as error:
            raise HttpError(status_code=400, message='; '.join(error.messages)) from error
        except PaymentProviderNotConfiguredError as error:
            raise HttpError(status_code=503, message='Онлайн-оплата временно недоступна') from error
        except PaymentProviderError as error:
            raise HttpError(status_code=502, message='Платёжный сервис недоступен, попробуйте позже') from error

        return {
            'payment_id': payment.pk,
            'status': payment.status,
            'amount': payment.amount,
            'confirmation_url': confirmation_url,
        }

    @route.post(
        path='/yookassa/webhook',
        summary='Webhook уведомлений ЮKassa',
        include_in_schema=False,
    )
    @decorate_view(csrf_exempt)
    def yookassa_webhook(self, request):
        """Принимает уведомление ЮKassa и применяет верифицированное состояние платежа.

        Данные из payload не считаются доверенными: состояние платежа
        перепроверяется запросом к API ЮKassa по id из уведомления.
        """

        if not _is_yookassa_webhook_source_allowed(request):
            raise HttpError(status_code=403, message='Недоверенный источник webhook')

        try:
            payload = orjson.loads(request.body)
        except orjson.JSONDecodeError as error:
            raise HttpError(status_code=400, message='Некорректный JSON') from error

        event = payload.get('event', '')
        payment_object = payload.get('object') or {}
        provider_payment_id = payment_object.get('id')

        if not event.startswith('payment.') or not provider_payment_id:
            # Незнакомые события подтверждаем, чтобы ЮKassa не ретраила их бесконечно
            return {'status': 'ignored'}

        provider = get_payment_provider(PaymentProviderChoices.YOOKASSA)
        if not provider.is_configured:
            raise HttpError(status_code=503, message='Провайдер не настроен')

        try:
            state = provider.fetch_payment(provider_payment_id)
        except PaymentProviderError as error:
            # 5xx заставит ЮKassa повторить уведомление позже
            raise HttpError(status_code=502, message='Не удалось верифицировать платёж') from error

        payment = services.apply_provider_payment_state(state)
        if payment is None:
            raise HttpError(status_code=404, message='Платёж не найден')

        return {'status': 'ok'}

    # ------------------------------------------------------------------
    # Сохранённые карты
    # ------------------------------------------------------------------

    @route.get(
        path='/cards',
        summary='Список сохранённых банковских карт',
        response=list[SavedCardSchema],
        auth=django_auth,
    )
    def list_cards(self, request):
        """Возвращает активные сохранённые карты текущего пользователя."""
        return list(SavedCard.objects.filter(user=request.user, is_active=True).order_by('-is_default', '-created_at'))

    @route.post(
        path='/cards/{int:card_id}/set_default',
        summary='Установить карту по умолчанию',
        response={200: SavedCardSchema},
        auth=django_auth,
    )
    def set_default_card(self, request, card_id: int):
        """Делает указанную карту основной для повторных списаний."""
        card = SavedCard.objects.filter(pk=card_id, user=request.user, is_active=True).first()
        if card is None:
            raise HttpError(status_code=404, message='Карта не найдена')
        card.set_as_default()
        return card

    @route.delete(
        path='/cards/{int:card_id}',
        summary='Удалить сохранённую карту',
        response={204: None},
        auth=django_auth,
    )
    def delete_card(self, request, card_id: int):
        """Soft-удаление карты (is_active=False)."""
        card = SavedCard.objects.filter(pk=card_id, user=request.user, is_active=True).first()
        if card is None:
            raise HttpError(status_code=404, message='Карта не найдена')
        card.is_active = False
        card.save(update_fields=['is_active', 'updated_at'])
        return 204, None
