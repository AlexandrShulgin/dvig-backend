"""Сервисный слой платежей.

Создание платежей и обработка событий провайдеров выполняются только здесь.
Успешная оплата фиксируется отдельно от статуса заказа.
"""

import logging

from decimal import Decimal
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.conf import settings
from django.utils import timezone
from django.db.models import Q
from django.core.exceptions import ValidationError

from order.models import Order, OrderStatusChoices

from .base import get_payment_provider, PaymentProviderError, ProviderPaymentState, ProviderPaymentResult
from .models import (
    CardBrand,
    SavedCard,
    CardIssuer,
    CardProduct,
    OrderPayment,
    PaymentTypeChoices,
    PaymentStatusChoices,
    PaymentProviderChoices,
)


logger = logging.getLogger(__name__)

#: Статусы платежа, в которых он считается «открытым» (нельзя создавать второй)
OPEN_PAYMENT_STATUSES = frozenset({PaymentStatusChoices.CREATED, PaymentStatusChoices.PENDING})
PAYMENT_CREATION_RETRY_WINDOW = timedelta(hours=23)


def unresolved_order_payments(order):
    """Платежи, по которым ещё возможно списание, кроме нетронутых черновиков"""

    return order.payments.filter(status__in=OPEN_PAYMENT_STATUSES).filter(
        Q(status=PaymentStatusChoices.PENDING)
        | Q(creation_started_at__isnull=False)
        | ~Q(provider_payment_id='')
        | ~Q(creation_payload={})
    )


def format_receipt_amount(amount) -> str:
    return f'{Decimal(str(amount)):.2f}'


def validate_payment_return_url(return_url: str | None) -> None:
    """Проверяет, что URL возврата ведёт на разрешённый HTTPS-хост"""

    if return_url is None:
        return

    try:
        parsed = urlsplit(return_url)
        port = parsed.port
    except ValueError as exc:
        raise ValidationError({'return_url': 'Некорректный URL возврата'}) from exc

    hostname = (parsed.hostname or '').lower().rstrip('.')
    allowed_hosts = {host.lower().rstrip('.') for host in settings.YOOKASSA_RETURN_URL_ALLOWED_HOSTS}
    if (
        parsed.scheme != 'https'
        or hostname not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ValidationError({'return_url': 'URL возврата должен вести на разрешённый HTTPS-хост'})


def validate_seller_payment_provider(*, order: Order, provider: str) -> None:
    if provider == PaymentProviderChoices.YOOKASSA and not order.seller.yookassa_available:
        raise ValidationError({'provider': 'Оплата через ЮKassa недоступна для продавца — физического лица'})


def create_payment_for_order(
    *,
    order: Order,
    provider: str = PaymentProviderChoices.YOOKASSA,
    return_url: str | None = None,
    save_payment_method: bool = False,
) -> tuple[OrderPayment, str | None]:
    """Создаёт платёж по заказу у провайдера и возвращает (платёж, ссылка на оплату).

    Если по заказу уже есть открытый платёж того же провайдера - переиспользует его.
    `save_payment_method=True` (согласие покупателя) просит провайдера сохранить карту —
    после успешной оплаты она будет привязана к покупателю.
    """

    validate_payment_return_url(return_url)
    provider_instance = get_payment_provider(provider)
    payment = _prepare_payment_for_order(order=order, provider=provider)
    if payment.provider_payment_id:
        state = provider_instance.fetch_payment(payment.provider_payment_id)
        apply_provider_payment_state(state)
        payment.refresh_from_db()
        if payment.status in {PaymentStatusChoices.PAID, PaymentStatusChoices.CANCELED}:
            return payment, None
        return payment, state.confirmation_url or payment.external_reference or None

    try:
        return send_payment_to_provider(
            payment, provider_instance, return_url=return_url, save_payment_method=save_payment_method
        )
    except PaymentProviderError:
        _reset_payment_creation(payment)
        raise


def send_payment_to_provider(
    payment: OrderPayment, provider, *, return_url=None, save_payment_method=False, receipt_items=None
) -> tuple[OrderPayment, str | None]:
    """Создаёт ссылку для уже зарезервированного локального платежа"""

    options = {'return_url': return_url, 'save_payment_method': save_payment_method}
    if receipt_items is not None:
        options['receipt_items'] = receipt_items
    result = provider.create_payment(payment, **options)
    payment = _apply_payment_creation_result(payment=payment, result=result)
    if result.paid and result.status == 'succeeded':
        payment = mark_payment_paid(payment)
    elif result.status == 'canceled':
        return mark_payment_canceled(payment), None
    return payment, result.confirmation_url


def create_local_payment(
    *,
    order: Order,
    amount: int,
    payment_type: str = PaymentTypeChoices.PREPAID,
    provider: str = PaymentProviderChoices.YOOKASSA,
    status: str = PaymentStatusChoices.PENDING,
) -> OrderPayment:
    """Создаёт локальную запись платежа на произвольную сумму без вызова провайдера.

    Используется, когда оплата проводится списанием с карты (confirmation_url не нужен).
    """

    if amount < 1:
        raise ValidationError({'amount': 'Сумма к оплате должна быть больше нуля'})

    validate_seller_payment_provider(order=order, provider=provider)

    return OrderPayment.objects.create(
        order=order,
        provider=provider,
        payment_type=payment_type,
        status=status,
        amount=amount,
    )


def create_partial_payment_for_order(
    *,
    order: Order,
    amount: int,
    save_payment_method: bool = False,
    return_url: str | None = None,
    payment_type: str = PaymentTypeChoices.PREPAID,
    receipt_items: list[dict] | None = None,
) -> tuple[OrderPayment, str | None]:
    """Создаёт платёж ЮKassa на произвольную сумму (не на total_snapshot) и ссылку на оплату.

    Нужен для оплаты выбранной подсуммы при выдаче на ПВЗ. Сверка суммы при
    подтверждении идёт по `payment.amount`, поэтому частичная сумма безопасна.
    `receipt_items` — позиции фискального чека на эту же сумму (54-ФЗ).
    """

    if amount < 1:
        raise ValidationError({'amount': 'Сумма к оплате должна быть больше нуля'})

    validate_payment_return_url(return_url)
    provider_instance = get_payment_provider(PaymentProviderChoices.YOOKASSA)
    payment = create_local_payment(order=order, amount=amount, payment_type=payment_type)

    try:
        result = provider_instance.create_payment(
            payment,
            return_url=return_url,
            save_payment_method=save_payment_method,
            receipt_items=receipt_items,
        )
    except PaymentProviderError:
        OrderPayment.objects.filter(pk=payment.pk).update(status=PaymentStatusChoices.CANCELED)
        raise

    update_fields = ['updated_at']
    if result.provider_payment_id:
        payment.provider_payment_id = result.provider_payment_id
        update_fields.append('provider_payment_id')
    if result.confirmation_url:
        payment.external_reference = result.confirmation_url
        update_fields.append('external_reference')
    payment.save(update_fields=update_fields)

    return payment, result.confirmation_url


def _ensure_full_order_payment_allowed(order):
    from pickup.models import PICKUP_ISSUE_SESSION_ACTIVE_STATUSES

    if order.issue_sessions.filter(status__in=PICKUP_ISSUE_SESSION_ACTIVE_STATUSES).exists():
        raise ValidationError({'order': 'Открыта выдача. Оплатите выбранные товары на странице заказа или ПВЗ'})
    if unresolved_order_payments(order).filter(payment_type=PaymentTypeChoices.COD).exists():
        raise ValidationError({'payment': 'Платёж за выдачу ещё проверяется. Повторите позже'})


@transaction.atomic
def _prepare_payment_for_order(*, order: Order, provider: str) -> OrderPayment:
    """Создаёт или выбирает локальный платёж без внешних API-вызовов"""

    order = Order.objects.select_for_update().get(pk=order.pk)
    _ensure_full_order_payment_allowed(order)
    validate_seller_payment_provider(order=order, provider=provider)

    if order.status == OrderStatusChoices.CANCELED:
        raise ValidationError({'order': 'Нельзя оплатить отменённый заказ'})
    if not order.delivery_quote_confirmed:
        raise ValidationError({'order': 'Дождитесь подтверждения стоимости получения заказа'})
    if order.total_snapshot < 1:
        raise ValidationError({'order': 'Сумма заказа должна быть больше нуля'})
    if order.payments.filter(paid_amount__gt=0).exists():
        raise ValidationError({'order': 'Заказ уже оплачен'})

    payment = (
        OrderPayment.objects.select_for_update()
        .filter(order=order, provider=provider, status__in=OPEN_PAYMENT_STATUSES)
        .order_by('-created_at')
        .first()
    )

    if (
        payment
        and payment.status == PaymentStatusChoices.PENDING
        and not payment.provider_payment_id
        and payment.updated_at > timezone.now() - timedelta(minutes=2)
    ):
        raise ValidationError({'payment': 'Платёж уже создаётся, повторите попытку позже'})
    if (
        payment
        and payment.status == PaymentStatusChoices.PENDING
        and not payment.provider_payment_id
        and not payment.creation_payload
    ):
        raise ValidationError({'payment': 'Неизвестный результат оплаты. Нужна сверка с провайдером'})
    if (
        payment
        and payment.creation_started_at
        and not payment.provider_payment_id
        and payment.creation_started_at < timezone.now() - PAYMENT_CREATION_RETRY_WINDOW
    ):
        raise ValidationError({'payment': 'Нужна сверка платежа с провайдером. Обратитесь в поддержку'})

    if payment and payment.amount != order.total_snapshot:
        if payment.creation_payload:
            raise ValidationError({'payment': 'Сумма изменилась после начала оплаты. Нужна сверка платежа'})
        if payment.status == PaymentStatusChoices.CREATED:
            payment.amount = order.total_snapshot
        else:
            payment.status = PaymentStatusChoices.CANCELED
            payment.save(update_fields=['status', 'updated_at'])
            payment = None

    if payment is None:
        payment = OrderPayment.objects.create(
            order=order,
            provider=provider,
            status=PaymentStatusChoices.PENDING,
            amount=order.total_snapshot,
        )
    elif payment.status == PaymentStatusChoices.CREATED:
        payment.status = PaymentStatusChoices.PENDING
        payment.save(update_fields=['amount', 'status', 'updated_at'])

    return payment


@transaction.atomic
def _apply_payment_creation_result(
    *,
    payment: OrderPayment,
    result: ProviderPaymentResult,
) -> OrderPayment:
    """Фиксирует результат создания платежа после ответа провайдера"""

    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.status == PaymentStatusChoices.CANCELED:
        raise ValidationError({'payment': 'Платёж уже отменён, создайте новый платёж'})

    update_fields = ['updated_at']
    if payment.status == PaymentStatusChoices.CREATED:
        payment.status = PaymentStatusChoices.PENDING
        update_fields.append('status')
    if payment.provider_payment_id and payment.provider_payment_id != result.provider_payment_id:
        raise PaymentProviderError('Провайдер вернул другой ID для существующего платежа')
    if not payment.provider_payment_id:
        payment.provider_payment_id = result.provider_payment_id
        update_fields.append('provider_payment_id')
    if result.confirmation_url:
        payment.external_reference = result.confirmation_url
        update_fields.append('external_reference')
    payment.save(update_fields=update_fields)

    return payment


@transaction.atomic
def _reset_payment_creation(payment: OrderPayment) -> None:
    """Возвращает локальный платёж в retry-состояние после ошибки создания у провайдера"""

    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.status == PaymentStatusChoices.PENDING and not payment.provider_payment_id:
        payment.status = PaymentStatusChoices.CREATED
        payment.save(update_fields=['status', 'updated_at'])


@transaction.atomic
def mark_payment_paid(
    payment: OrderPayment,
    *,
    paid_amount: int | None = None,
    paid_at=None,
) -> OrderPayment:
    """Идемпотентно отмечает платёж оплаченным"""

    from pickup.issue_services import confirm_session_payment

    order = Order.objects.select_for_update().get(pk=payment.order_id)
    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.paid_amount > 0:
        confirm_session_payment(payment)
        return payment
    was_canceled = payment.status == PaymentStatusChoices.CANCELED

    payment.status = PaymentStatusChoices.PAID
    payment.paid_amount = paid_amount if paid_amount is not None else payment.amount
    payment.paid_at = paid_at or timezone.now()
    payment.full_clean()
    payment.save(update_fields=['status', 'paid_amount', 'paid_at', 'updated_at'])

    # Финансы: приход по оплате (идемпотентно). Ошибка проводки не должна
    # ломать процесс оплаты - её можно завести вручную.
    try:
        from finance.services import record_order_payment_income

        record_order_payment_income(payment)
    except Exception:
        logger.exception('Failed to record finance income for payment %s', payment.pk)

    if order.status == OrderStatusChoices.CANCELED:
        refund_yookassa_payments_for_canceled_order(order)
        return payment
    if was_canceled:
        from .models import PaymentRefund

        PaymentRefund.objects.get_or_create(
            payment=payment,
            request_key='late-payment',
            defaults={
                'amount': payment.paid_amount,
                'status': 'review',
                'last_error': 'Поздняя оплата отменённого платежа; нужна сверка чека и возврат',
            },
        )
        logger.error('Late payment %s requires refund review', payment.pk)
        return payment
    confirm_session_payment(payment)
    from order.notifications import notify_customer_payment_received

    payment_id = payment.pk
    transaction.on_commit(lambda: notify_customer_payment_received(payment_id))

    # Дропшиппинг: после оплаты создаём черновики заказов поставщикам
    # по позициям на виртуальных складах (идемпотентно). Оформление у
    # поставщика - отдельное действие менеджера или автоматики.
    from suppliers.services import create_supplier_orders_for_order

    create_supplier_orders_for_order(order)

    return payment


@transaction.atomic
def mark_payment_canceled(payment: OrderPayment) -> OrderPayment:
    """Идемпотентно отмечает платёж отменённым (на стороне провайдера)"""

    payment = OrderPayment.objects.select_for_update().get(pk=payment.pk)
    if payment.status in {PaymentStatusChoices.CANCELED, PaymentStatusChoices.PAID}:
        return payment

    payment.status = PaymentStatusChoices.CANCELED
    payment.save(update_fields=['status', 'updated_at'])

    return payment


def build_receipt_item(unit) -> dict:
    """Формирует позицию чека для ЮKassa из единицы выполнения заказа."""
    return {
        'description': str(unit.product)[:128],
        'quantity': '1.000',
        'amount': {'value': format_receipt_amount(unit.retail_amount), 'currency': 'RUB'},
        'vat_code': 1,  # без НДС
        'payment_mode': 'full_payment',
        'payment_subject': 'commodity',
    }


def build_receipt_service_item(name: str, amount: int) -> dict:
    return {
        'description': name[:128],
        'quantity': '1.000',
        'amount': {'value': format_receipt_amount(amount), 'currency': 'RUB'},
        'vat_code': 1,
        'payment_mode': 'full_payment',
        'payment_subject': 'service',
    }


def build_order_service_receipt_items(order: Order) -> list[dict]:
    return [
        build_receipt_service_item(item['name'], item['amount']) for item in getattr(order, 'service_fee_items', ())
    ]


def _mark_units_refunded(units: list, payment: OrderPayment, *, amounts=None, occurred_at=None, user=None) -> None:
    if not units:
        return

    now = occurred_at or timezone.now()
    for unit in units:
        if amounts and not amounts[str(unit.pk)]:
            continue
        unit.customer_refund_payment = payment
        unit.customer_refunded_at = max(filter(None, [unit.customer_refunded_at, now]))
        unit.customer_refunded_amount += amounts[str(unit.pk)] if amounts else unit.retail_amount
        if user is not None:
            unit.customer_refunded_by = user
        unit.updated_at = timezone.now()

    from fulfillment.models import FulfillmentUnit

    FulfillmentUnit.objects.bulk_update(
        units,
        [
            'customer_refund_payment',
            'customer_refunded_at',
            'customer_refunded_amount',
            'customer_refunded_by',
            'updated_at',
        ],
    )


def _build_order_refund_receipt_items(order: Order) -> tuple[list, list[dict], Decimal]:
    units = list(
        order.fulfillment_units.select_related('order_item', 'product').order_by('order_item_id', 'unit_number')
    )
    units = [unit for unit in units if unit.customer_refunded_amount < unit.retail_amount]
    receipt_items = []
    receipt_total = Decimal(0)
    for unit in units:
        remaining = unit.retail_amount - unit.customer_refunded_amount
        row = build_receipt_item(unit)
        row['amount']['value'] = f'{remaining}.00'
        receipt_items.append(row)
        receipt_total += Decimal(remaining)

    for receipt_item in build_order_service_receipt_items(order):
        receipt_items.append(receipt_item)
        receipt_total += Decimal(receipt_item['amount']['value'])

    return units, receipt_items, receipt_total


def refund_yookassa_payments_for_canceled_order(order: Order) -> int:
    """Сохраняет поручение на полный возврат единственного онлайн-платежа заказа"""
    payments = list(
        order.payments.filter(
            provider=PaymentProviderChoices.YOOKASSA,
            status__in={PaymentStatusChoices.PAID, PaymentStatusChoices.PARTIALLY_REFUNDED},
        )
    )
    for payment in payments:
        if payment.refunds.filter(status__in=('pending', 'review')).exists():
            continue
        units, receipt, total = _build_order_refund_receipt_items(order)
        from payment.refunds import request_refund

        remaining = payment.paid_amount - payment.refunded_amount
        if len(payments) > 1 or total != Decimal(remaining) or not payment.provider_payment_id:
            from .models import PaymentRefund

            PaymentRefund.objects.get_or_create(
                payment=payment,
                request_key='cancel-order-review',
                defaults={
                    'amount': remaining,
                    'status': 'review',
                    'last_error': 'Для возврата оплаты отменённого заказа требуется ручная сверка чека',
                },
            )
            logger.error('Canceled order payment %s requires refund review', payment.pk)
            continue

        request_refund(
            payment,
            units=units,
            receipt_items=receipt,
            amount=int(total),
            request_key='cancel-order',
            unit_amounts={str(unit.pk): unit.retail_amount - unit.customer_refunded_amount for unit in units},
        )
    return 0  # Подтверждение возврата приходит отдельно от отмены заказа


def charge_cod_with_saved_card(
    payment: OrderPayment,
    saved_card,
    selected_units: list,
    *,
    extra_amount: int = 0,
    extra_receipt_items: list[dict] | None = None,
) -> OrderPayment:
    """Списывает COD-платёж с привязанной карты клиента за выбранные единицы.

    Вызывает YooKassa API и помечает платёж оплаченным.
    Поднимает PaymentProviderError если списание не прошло.
    """
    from .providers import YooKassaProvider

    validate_seller_payment_provider(order=payment.order, provider=PaymentProviderChoices.YOOKASSA)

    amount = sum(u.retail_amount for u in selected_units) + extra_amount
    if amount <= 0:
        raise ValidationError({'amount': 'Сумма к оплате должна быть больше нуля'})

    receipt_items = [build_receipt_item(u) for u in selected_units] + (extra_receipt_items or [])
    provider = YooKassaProvider()
    result = provider.charge_saved_card(payment, saved_card=saved_card, amount=amount, receipt_items=receipt_items)

    payment = _apply_payment_creation_result(payment=payment, result=result)

    if result.paid and result.status == 'succeeded':
        return mark_payment_paid(payment, paid_amount=amount)

    if result.status == 'pending':
        return payment

    if result.status == 'canceled':
        mark_payment_canceled(payment)
        raise PaymentProviderError('ЮKassa отменила списание с привязанной карты')

    raise PaymentProviderError(f'ЮKassa вернула неожиданный статус списания: {result.status or "неизвестен"}')


def refund_units(payment: OrderPayment, units: list, *, strict: bool = False) -> int:
    """Создаёт возврат в ЮKassa за переданные единицы товара

    Обновляет payment.refunded_amount и статус платежа (partially_refunded / refunded).
    Если strict=False и провайдер не ЮKassa или нет provider_payment_id — логирует предупреждение и пропускает.
    Поднимает PaymentProviderError при ошибке API.
    """
    if not units:
        return 0

    if payment.provider != PaymentProviderChoices.YOOKASSA:
        message = f'Для платежа {payment.pk} нельзя создать возврат: провайдер не ЮKassa'
        if strict:
            raise ValidationError({'payment': message})
        logger.warning('Skipping refund for payment %s: provider %s is not Yookassa', payment.pk, payment.provider)
        return 0

    if not payment.provider_payment_id:
        message = f'Для платежа {payment.pk} нельзя создать возврат: нет ID платежа провайдера'
        if strict:
            raise ValidationError({'payment': message})
        logger.warning('Skipping refund for payment %s: no provider_payment_id', payment.pk)
        return 0

    from payment.refunds import request_refund

    request_refund(
        payment,
        units=units,
        amount=sum(unit.retail_amount for unit in units),
        receipt_items=[build_receipt_item(unit) for unit in units],
    )
    return 0  # Только подтверждённый провайдером возврат меняет paid/refunded суммы


def refund_refused_units(payment: OrderPayment, refused_units: list) -> None:
    """Создаёт возврат в ЮKassa за отказанные при выдаче единицы товара"""

    refund_units(payment, refused_units, strict=False)


def apply_provider_payment_state(state: ProviderPaymentState) -> OrderPayment | None:
    """Применяет проверенное состояние провайдера и возвращает найденный локальный платёж"""

    payment = OrderPayment.objects.filter(provider_payment_id=state.provider_payment_id).first()
    if payment is None and state.metadata:
        order_payment_id = state.metadata.get('order_payment_id')
        if order_payment_id and str(order_payment_id).isdigit():
            payment = OrderPayment.objects.filter(pk=int(order_payment_id)).first()

    if payment is None:
        logger.warning('Provider payment %s has no matching OrderPayment', state.provider_payment_id)
        return None

    if payment.provider_payment_id and payment.provider_payment_id != state.provider_payment_id:
        logger.error('Provider payment ID mismatch for local payment %s', payment.pk)
        return None

    if state.paid and state.status == 'succeeded':
        if state.amount != payment.amount:
            logger.error(
                'Provider payment %s amount mismatch: expected %s, got %s',
                state.provider_payment_id,
                payment.amount,
                state.amount,
            )
            return payment

        if not payment.provider_payment_id:
            with transaction.atomic():
                locked = OrderPayment.objects.select_for_update().get(pk=payment.pk)
                if locked.provider_payment_id and locked.provider_payment_id != state.provider_payment_id:
                    raise PaymentProviderError('Платёж уже связан с другим ID провайдера')
                locked.provider_payment_id = state.provider_payment_id
                locked.save(update_fields=['provider_payment_id', 'updated_at'])
            payment.provider_payment_id = state.provider_payment_id

        payment = mark_payment_paid(payment, paid_amount=state.amount)
        # Привязка карты не должна ломать подтверждение оплаты
        try:
            save_card_from_payment_state(payment, state)
        except Exception:
            logger.exception('Failed to save card for payment %s', payment.pk)
        return payment

    if state.status == 'canceled':
        return mark_payment_canceled(payment)

    return payment


def _resolve_card_brand(method) -> CardBrand | None:
    if not method.brand_code:
        return None

    brand, _ = CardBrand.objects.get_or_create(
        code=method.brand_code,
        defaults={'name': method.brand_name or method.brand_code},
    )
    return brand


def _resolve_card_product(method) -> CardProduct | None:
    if not method.card_product_code and not method.card_product_name:
        return None

    product, _ = CardProduct.objects.get_or_create(
        code=method.card_product_code or method.card_product_name,
        defaults={'name': method.card_product_name or method.card_product_code},
    )
    return product


def _resolve_card_issuer(method) -> CardIssuer | None:
    if not method.issuer_name:
        return None

    issuer, _ = CardIssuer.objects.get_or_create(
        name=method.issuer_name,
        country=method.issuer_country or '',
    )
    return issuer


def save_card_from_payment_state(payment: OrderPayment, state: ProviderPaymentState) -> SavedCard | None:
    """Привязывает карту покупателю по данным успешного платежа (идемпотентно).

    Карта сохраняется только если провайдер вернул сохранённый способ оплаты
    (`save_payment_method` при создании платежа = согласие покупателя).
    Первая карта пользователя становится основной.
    """

    method = state.payment_method
    if method is None or not method.saved or not method.id:
        return None

    user = payment.order.customer
    if user is None:
        return None

    card, created = SavedCard.objects.get_or_create(
        user=user,
        provider=payment.provider,
        payment_method_id=method.id,
        defaults={
            'brand': _resolve_card_brand(method),
            'product': _resolve_card_product(method),
            'issuer': _resolve_card_issuer(method),
            'last4': method.last4,
            'expires_month': method.expiry_month or 0,
            'expires_year': method.expiry_year or 0,
            'first6': method.first6,
            'title': method.title,
        },
    )

    if created:
        logger.info('Saved card %s for user %s from payment %s', card.pk, user.pk, payment.pk)
        # Делаем карту основной, если у пользователя ещё нет основной
        if not SavedCard.objects.filter(user=user, is_default=True).exclude(pk=card.pk).exists():
            card.set_as_default()

    return card
