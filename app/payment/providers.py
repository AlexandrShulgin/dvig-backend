"""Реализации платёжных провайдеров"""

import logging

import re

from decimal import Decimal
from urllib.parse import quote

from django.conf import settings
from django.utils import timezone

from .base import (
    BasePaymentProvider,
    PaymentProviderError,
    ProviderPaymentState,
    ProviderRefundResult,
    ProviderPaymentMethod,
    ProviderPaymentResult,
    PaymentProviderNotConfiguredError,
)
from .models import PaymentProviderChoices


logger = logging.getLogger(__name__)

#: Человекочитаемые названия для известных брендов карт ЮKassa (по нормализованному коду)
_KNOWN_BRAND_NAMES = {
    'mir': 'Мир',
    'visa': 'Visa',
    'mastercard': 'Mastercard',
    'maestro': 'Maestro',
    'unionpay': 'UnionPay',
    'jcb': 'JCB',
    'americanexpress': 'American Express',
    'dinersclub': 'Diners Club',
    'discovercard': 'Discover',
}


def _normalize_brand(raw: str | None) -> tuple[str, str]:
    """Возвращает (код, название) бренда карты по строке card_type от ЮKassa."""

    code = ''.join(ch for ch in (raw or '').lower() if ch.isalnum())
    if not code:
        return '', ''

    return code, _KNOWN_BRAND_NAMES.get(code, raw or code)


def _to_int_or_none(value) -> int | None:
    try:
        return int(value)
    except TypeError, ValueError:
        return None


class YooKassaProvider(BasePaymentProvider):
    """Эквайринг ЮKassa (redirect-сценарий)"""

    code = PaymentProviderChoices.YOOKASSA

    @property
    def is_configured(self) -> bool:
        return bool(settings.YOOKASSA_SHOP_ID and settings.YOOKASSA_SECRET_KEY)

    def _configure(self) -> None:
        if not self.is_configured:
            raise PaymentProviderNotConfiguredError(
                'ЮKassa не настроена: задайте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY'
            )

        from yookassa import Configuration

        Configuration.configure(settings.YOOKASSA_SHOP_ID, settings.YOOKASSA_SECRET_KEY)

    @staticmethod
    def _build_receipt_customer(customer) -> dict:
        """Формирует блок «customer» для чека ЮKassa.

        ЮKassa принимает оба поля одновременно — передаём всё что есть.
        Телефон нужно передавать без «+»: 79991234567.
        """
        result: dict = {}
        if getattr(customer, 'email', None):
            result['email'] = customer.email
        if getattr(customer, 'phone', None):
            phone = re.compile(r'\D+').sub('', str(customer.phone))
            if phone:
                result['phone'] = phone
        return result

    @staticmethod
    def _build_receipt(payment) -> dict | None:
        """Формирует чек для ЮKassa (54-ФЗ) из позиций заказа.

        Возвращает None, если недостаточно данных (нет контакта клиента или позиций).
        """
        from order.models import OrderItem, OrderItemStatusChoices

        receipt_customer = YooKassaProvider._build_receipt_customer(payment.order.customer)

        if not receipt_customer:
            logger.warning('YooKassa: cannot build receipt for payment %s — no customer contact', payment.pk)
            return None

        items = list(
            OrderItem.objects.filter(
                order_id=payment.order_id,
                status__in=(OrderItemStatusChoices.PENDING, OrderItemStatusChoices.CONFIRMED),
            ).select_related('product')
        )
        if not items:
            logger.warning('YooKassa: cannot build receipt for payment %s — no order items', payment.pk)
            return None

        from payment.services import format_receipt_amount, build_order_service_receipt_items

        receipt_items = []
        receipt_total = Decimal(0)
        for item in items:
            unit_price = max(
                (item.retail_price_snapshot or 0) - (getattr(item, 'discount_snapshot', 0) or 0),
                0,
            )
            quantity = item.quantity or 0
            if unit_price <= 0 or quantity <= 0:
                continue
            receipt_items.append(
                {
                    'description': str(item.product)[:128],
                    'quantity': f'{quantity}.000',
                    'amount': {'value': format_receipt_amount(unit_price), 'currency': 'RUB'},
                    'vat_code': 1,  # без НДС
                    'payment_mode': 'full_payment',
                    'payment_subject': 'commodity',
                }
            )
            receipt_total += Decimal(str(unit_price)) * quantity

        for receipt_item in build_order_service_receipt_items(payment.order):
            receipt_items.append(receipt_item)
            receipt_total += Decimal(receipt_item['amount']['value'])

        if not receipt_items:
            logger.warning('YooKassa: cannot build receipt for payment %s — no billable items', payment.pk)
            return None

        if receipt_total != Decimal(str(payment.amount)):
            logger.warning(
                'YooKassa: skip receipt for payment %s because receipt total %s != payment amount %s',
                payment.pk,
                receipt_total,
                payment.amount,
            )
            return None

        return {'customer': receipt_customer, 'items': receipt_items}

    def create_payment(
        self,
        payment,
        *,
        return_url: str | None = None,
        save_payment_method: bool = False,
        receipt_items: list[dict] | None = None,
    ) -> ProviderPaymentResult:
        self._configure()

        from payment.services import format_receipt_amount

        payload: dict = {
            'amount': {'value': format_receipt_amount(payment.amount), 'currency': 'RUB'},
            'confirmation': {
                'type': 'redirect',
                'return_url': return_url or settings.YOOKASSA_RETURN_URL,
            },
            'capture': True,
            'description': f'Заказ №{payment.order.number}',
            'metadata': {
                'order_payment_id': str(payment.pk),
                'order_number': str(payment.order.number),
            },
        }
        if save_payment_method:
            # Просим ЮKassa сохранить карту: после успешной оплаты в payment.payment_method
            # вернётся переиспользуемый id для рекуррентных списаний.
            payload['save_payment_method'] = True

        # ID покупателя в нашей системе: ЮKassa группирует по нему сохранённые
        # способы оплаты (и показывает карты пользователя в виджете).
        customer_id = getattr(payment.order, 'customer_id', None)
        if customer_id is not None:
            payload['merchant_customer_id'] = str(customer_id)

        if payment.creation_payload:
            payload = payment.creation_payload
        elif receipt_items:
            # Частичная оплата: чек собран из выбранных позиций (сумма совпадает с payment.amount)
            receipt_customer = self._build_receipt_customer(payment.order.customer)
            if receipt_customer:
                payload['receipt'] = {'customer': receipt_customer, 'items': receipt_items}
            else:
                logger.warning('YooKassa: no customer contact for receipt on OrderPayment %s', payment.pk)
        else:
            receipt = self._build_receipt(payment)
            if receipt:
                payload['receipt'] = receipt

        payload, first_attempt = self._persist_creation_payload(payment, payload)
        prefix = 'dvig-cod-charge' if 'payment_method_id' in payload else 'dvig-order-payment'
        yk_payment = self._submit_creation(payment, payload, prefix, first_attempt=first_attempt)

        confirmation = getattr(yk_payment, 'confirmation', None)
        return ProviderPaymentResult(
            provider_payment_id=yk_payment.id,
            confirmation_url=getattr(confirmation, 'confirmation_url', None),
            status=getattr(yk_payment, 'status', '') or '',
            paid=bool(getattr(yk_payment, 'paid', False)),
        )

    @staticmethod
    def _persist_creation_payload(payment, payload: dict) -> tuple[dict, bool]:
        """Фиксирует исходный запрос, чтобы повторить его с прежним ключом идемпотентности"""

        from django.db import transaction

        from .models import OrderPayment, PaymentStatusChoices

        with transaction.atomic():
            locked = OrderPayment.objects.select_for_update().get(pk=payment.pk)
            if locked.status == PaymentStatusChoices.CANCELED:
                raise PaymentProviderError('Платёж отменён до отправки в ЮKassa')
            if locked.creation_payload:
                return locked.creation_payload, False
            first_attempt = not locked.creation_started_at and not locked.provider_payment_id
            locked.creation_payload = payload
            locked.creation_started_at = timezone.now()
            locked.save(update_fields=['creation_payload', 'creation_started_at', 'updated_at'])
            return payload, first_attempt

    @staticmethod
    def _submit_creation(payment, payload, prefix, *, first_attempt):
        """Отменяет новый резерв выдачи при однозначном отказе ЮKassa"""

        from yookassa import Payment
        from yookassa.domain.exceptions import ForbiddenError, BadRequestError, UnauthorizedError

        from .models import OrderPayment, PaymentStatusChoices

        try:
            return Payment.create(payload, f'{prefix}-{payment.pk}')
        except Exception as error:
            if (
                first_attempt
                and payment.is_cod
                and isinstance(error, (BadRequestError, ForbiddenError, UnauthorizedError))
            ):
                OrderPayment.objects.filter(
                    pk=payment.pk, status=PaymentStatusChoices.CREATED, provider_payment_id=''
                ).update(status=PaymentStatusChoices.CANCELED, updated_at=timezone.now())
            response = getattr(error, 'response', None)
            details = getattr(response, 'text', None) or str(error)
            logger.exception(
                'YooKassa create payment failed for OrderPayment %s (order %s). Response: %s',
                payment.pk,
                payment.order.number,
                details,
            )
            raise PaymentProviderError('Не удалось создать платёж в ЮKassa') from error

    def fetch_payment(self, provider_payment_id: str) -> ProviderPaymentState:
        self._configure()

        import requests

        from yookassa import Configuration
        from yookassa.domain.response import PaymentResponse

        try:
            if not isinstance(provider_payment_id, str) or not provider_payment_id:
                raise ValueError('Invalid payment_id value')
            # SDK не задаёт сетевой timeout и маскирует RequestException через e.response.status_code.
            url = f'{Configuration.api_endpoint()}/payments/{quote(provider_payment_id, safe="")}'
            with requests.get(
                url,
                auth=(settings.YOOKASSA_SHOP_ID, settings.YOOKASSA_SECRET_KEY),
                timeout=(10, 30),
            ) as response:
                response.raise_for_status()
                yk_payment = PaymentResponse(response.json())
        except Exception as error:
            logger.exception('YooKassa fetch payment %s failed', provider_payment_id)
            raise PaymentProviderError('Не удалось получить платёж из ЮKassa') from error

        amount_value = Decimal(yk_payment.amount.value)
        return ProviderPaymentState(
            provider_payment_id=yk_payment.id,
            status=yk_payment.status,
            paid=bool(yk_payment.paid),
            amount=int(amount_value),
            metadata=dict(yk_payment.metadata or {}),
            payment_method=self._extract_payment_method(getattr(yk_payment, 'payment_method', None)),
            confirmation_url=getattr(getattr(yk_payment, 'confirmation', None), 'confirmation_url', None),
        )

    @staticmethod
    def _extract_payment_method(payment_method) -> ProviderPaymentMethod | None:
        """Достаёт данные привязанной карты из ответа ЮKassa (если она сохранена)"""

        if payment_method is None:
            return None

        method_id = getattr(payment_method, 'id', '')
        if not method_id:
            return None

        card = getattr(payment_method, 'card', None)
        card_product = getattr(card, 'card_product', None)
        brand_code, brand_name = _normalize_brand(getattr(card, 'card_type', None))
        return ProviderPaymentMethod(
            id=method_id,
            saved=bool(getattr(payment_method, 'saved', False)),
            last4=getattr(card, 'last4', '') or '',
            expiry_month=_to_int_or_none(getattr(card, 'expiry_month', None)),
            expiry_year=_to_int_or_none(getattr(card, 'expiry_year', None)),
            first6=getattr(card, 'first6', '') or '',
            title=getattr(payment_method, 'title', '') or '',
            brand_code=brand_code,
            brand_name=brand_name,
            card_product_code=getattr(card_product, 'code', '') or '',
            card_product_name=getattr(card_product, 'name', '') or '',
            issuer_country=getattr(card, 'issuer_country', '') or '',
            issuer_name=getattr(card, 'issuer_name', '') or '',
        )

    def create_refund(self, payment, *, refund_amount: int, receipt_items: list[dict]) -> ProviderRefundResult:
        """Создаёт возврат в ЮKassa с фискальным чеком."""
        self._configure()

        from yookassa import Refund

        receipt_customer = self._build_receipt_customer(payment.order.customer)
        from payment.services import format_receipt_amount

        idempotency_key = (
            getattr(payment, 'refund_idempotency_key', None)
            or f'dvig-refund-{payment.pk}-{payment.refunded_amount}-{refund_amount}'
        )
        try:
            refund = Refund.create(
                {
                    'payment_id': payment.provider_payment_id,
                    'amount': {'value': format_receipt_amount(refund_amount), 'currency': 'RUB'},
                    'receipt': {
                        'customer': receipt_customer,
                        'items': receipt_items,
                    },
                },
                idempotency_key,
            )
        except Exception as error:
            logger.exception('YooKassa create refund failed for OrderPayment %s', payment.pk)
            raise PaymentProviderError('Не удалось создать возврат в ЮKassa') from error

        return ProviderRefundResult(
            provider_refund_id=refund.id,
            status=refund.status,
            provider_payment_id=refund.payment_id,
            amount=int(Decimal(refund.amount.value)),
        )

    def charge_saved_card(
        self, payment, *, saved_card, amount: int, receipt_items: list[dict] | None = None
    ) -> ProviderPaymentResult:
        """Рекуррентное списание с привязанной карты клиента (COD при выдаче)"""

        self._configure()

        from payment.services import format_receipt_amount

        receipt_customer = self._build_receipt_customer(payment.order.customer)

        payload: dict = {
            'amount': {'value': format_receipt_amount(amount), 'currency': 'RUB'},
            'capture': True,
            'payment_method_id': saved_card.payment_method_id,
            'description': f'Наложенный платёж | Заказ №{payment.order.number}',
            'metadata': {
                'order_payment_id': str(payment.pk),
                'order_number': str(payment.order.number),
            },
        }
        if receipt_items and receipt_customer:
            payload['receipt'] = {
                'customer': receipt_customer,
                'items': receipt_items,
            }

        payload, first_attempt = self._persist_creation_payload(payment, payload)
        if 'payment_method_id' not in payload:
            raise PaymentProviderError('Для платежа уже создана ссылка для покупателя')
        yk_payment = self._submit_creation(payment, payload, 'dvig-cod-charge', first_attempt=first_attempt)

        return ProviderPaymentResult(
            provider_payment_id=yk_payment.id,
            status=getattr(yk_payment, 'status', '') or '',
            paid=bool(getattr(yk_payment, 'paid', False)),
        )

    def fetch_refund(self, provider_refund_id: str) -> ProviderRefundResult:
        self._configure()
        from yookassa import Refund

        try:
            refund = Refund.find_one(provider_refund_id)
        except Exception as error:
            raise PaymentProviderError('Не удалось сверить возврат в ЮKassa') from error
        return ProviderRefundResult(
            provider_refund_id=refund.id,
            status=refund.status,
            provider_payment_id=refund.payment_id,
            amount=int(Decimal(refund.amount.value)),
        )
