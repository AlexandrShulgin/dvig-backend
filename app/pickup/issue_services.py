"""Сервисы сеанса выдачи заказа на ПВЗ с динамической оплатой.

Жизненный цикл: `start_issue_session` (awaiting_payment) → оплата (картой через
`charge_session_with_card` или по ссылке через `create_session_payment_link` +
`sync_session_payment`) → `complete_issue` (выдача единиц и завершение заказа).
На один ПВЗ допускается только один активный сеанс.
"""

import logging

from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from order.models import Order, OrderStatusChoices
from payment.models import OrderPayment, PaymentTypeChoices, PaymentStatusChoices, PaymentProviderChoices

from .models import (
    PickupIssueSession,
    PickupIssueSessionStatusChoices,
    PICKUP_ISSUE_SESSION_ACTIVE_STATUSES,
)


logger = logging.getLogger(__name__)


class IssueSessionError(ValidationError):
    """Ошибка сеанса выдачи ПВЗ"""


def get_active_session(pickup_point) -> PickupIssueSession | None:
    """Текущий активный сеанс выдачи на ПВЗ (для публичной страницы /pvz/{id})."""

    return (
        PickupIssueSession.objects.filter(
            pickup_point=pickup_point,
            status__in=PICKUP_ISSUE_SESSION_ACTIVE_STATUSES,
        )
        .select_related('order', 'payment')
        .order_by('-created_at')
        .first()
    )


def get_session_for_order(order) -> PickupIssueSession | None:
    """Активный сеанс выдачи для конкретного заказа (для рабочего места менеджера)."""

    return (
        PickupIssueSession.objects.filter(
            order=order,
            status__in=PICKUP_ISSUE_SESSION_ACTIVE_STATUSES,
        )
        .select_related('order', 'payment')
        .order_by('-created_at')
        .first()
    )


def _order_service_amount(order) -> int:
    return sum(item['amount'] for item in getattr(order, 'service_fee_items', ()))


def _session_amount(order, taken_units) -> int:
    return sum(int(unit.retail_amount) for unit in taken_units) + _order_service_amount(order)


@transaction.atomic
def refresh_session_amount(session: PickupIssueSession) -> PickupIssueSession:
    if session.status != PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        return session

    session = _lock_session(session)
    if session.status == PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        _refresh_locked_amount(session)
    return session


def _refresh_locked_amount(session: PickupIssueSession) -> None:
    if session.payment and session.payment.status != PaymentStatusChoices.CANCELED:
        return
    amount = _session_amount(session.order, session.taken_units.select_related('order_item'))
    if session.amount != amount:
        session.amount = amount
        session.save(update_fields=['amount', 'updated_at'])


def _lock_session(session: PickupIssueSession) -> PickupIssueSession:
    order = Order.objects.select_for_update().get(pk=session.order_id)
    locked = PickupIssueSession.objects.select_for_update().get(pk=session.pk)
    locked.order = order
    return locked


def reconcile_previous_order_payments(order, *, exclude_payment_id=None) -> None:
    """Сверяет начатые платежи ЮKassa до создания сеанса выдачи"""

    from payment.base import get_payment_provider
    from payment.services import apply_provider_payment_state

    candidates = (
        order.payments.filter(
            provider=PaymentProviderChoices.YOOKASSA,
            status__in=(PaymentStatusChoices.CREATED, PaymentStatusChoices.PENDING, PaymentStatusChoices.CANCELED),
        )
        .exclude(pk=exclude_payment_id)
        .exclude(provider_payment_id='')
    )
    for payment in candidates:
        provider = get_payment_provider(payment.provider)
        state = provider.fetch_payment(payment.provider_payment_id)
        apply_provider_payment_state(state)
        if state.status not in {'succeeded', 'canceled'}:
            raise IssueSessionError('Покупатель уже начал оплату. Дождитесь результата перед началом выдачи.')


def _ensure_order_can_pay(order, *, session_payment_id=None) -> None:
    from payment.services import unresolved_order_payments

    if order.status == OrderStatusChoices.CANCELED:
        raise IssueSessionError('Заказ отменён.')
    if not order.delivery_quote_confirmed:
        raise IssueSessionError('Дождитесь подтверждения стоимости получения заказа.')
    if order.payments.exclude(pk=session_payment_id).filter(paid_amount__gt=0).exists():
        raise IssueSessionError('Заказ уже оплачен. Обновите страницу выдачи.')
    if unresolved_order_payments(order).exclude(pk=session_payment_id).exists():
        raise IssueSessionError('Покупатель уже начал оплату. Дождитесь результата перед началом новой оплаты.')


@transaction.atomic
def start_issue_session(*, order, pickup_point, manager, taken_units, expires_at=None) -> PickupIssueSession:
    """Открывает сеанс выдачи и привязывает заказ к ПВЗ. Сумма = подсумма забираемых единиц.

    `taken_units` — выбор клиента (что забирает). Отказ отдельно не хранится:
    он выводится на завершении как issuable-единицы заказа минус выбранные.
    """

    order = Order.objects.select_for_update().get(pk=order.pk)
    _ensure_order_can_pay(order)
    if get_session_for_order(order) is not None or get_active_session(pickup_point) is not None:
        raise IssueSessionError('На этом ПВЗ уже есть активная выдача. Завершите её перед началом новой.')

    if not taken_units:
        raise IssueSessionError('Не выбрано ни одной единицы к выдаче.')

    amount = _session_amount(order, taken_units)

    session = PickupIssueSession.objects.create(
        pickup_point=pickup_point,
        order=order,
        manager=manager,
        amount=amount,
        status=PickupIssueSessionStatusChoices.AWAITING_PAYMENT,
        expires_at=expires_at,
    )
    session.taken_units.set(taken_units)

    return session


@transaction.atomic
def _reserve_session_payment(session, *, expected_amount=None):
    """Привязывает платёж под блокировкой заказа до запроса в ЮKassa"""

    from payment.services import create_local_payment

    session = _lock_session(session)
    if session.status != PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        raise IssueSessionError('Сеанс выдачи не ожидает оплаты.')
    _ensure_order_can_pay(session.order, session_payment_id=session.payment_id)
    if session.payment and session.payment.updated_at < timezone.now() - timedelta(minutes=2):
        _cancel_unsent_payment(session)
    _refresh_locked_amount(session)
    if expected_amount is not None and str(session.amount) != expected_amount:
        raise IssueSessionError('Сумма выдачи изменилась. Проверьте состав и повторите оплату.')
    if session.payment and session.payment.status != PaymentStatusChoices.CANCELED:
        if session.payment.amount != session.amount:
            raise IssueSessionError('Сумма предыдущего платежа отличается от суммы выдачи. Нужна сверка оплаты.')
        return session, False

    session.payment = create_local_payment(
        order=session.order,
        amount=session.amount,
        payment_type=PaymentTypeChoices.COD,
        status=PaymentStatusChoices.CREATED,
    )
    session.save(update_fields=['payment', 'updated_at'])
    return session, True


def _cancel_unsent_payment(session: PickupIssueSession) -> None:
    """Отменяет только резерв, запрос для которого ещё не был отправлен провайдеру"""

    payment = OrderPayment.objects.select_for_update().get(pk=session.payment_id)
    if payment.status == PaymentStatusChoices.CREATED and not (payment.creation_payload or payment.provider_payment_id):
        payment.status = PaymentStatusChoices.CANCELED
        payment.save(update_fields=['status', 'updated_at'])
    session.payment = payment


def create_session_payment_link(
    session: PickupIssueSession, *, save_payment_method=False, return_url=None, expected_amount=None
) -> str | None:
    """Создаёт или переиспользует ссылку на платёж за выбранные единицы"""

    from payment.base import get_payment_provider, PaymentProviderNotConfiguredError
    from payment.services import (
        build_receipt_item,
        mark_payment_canceled,
        send_payment_to_provider,
        validate_payment_return_url,
        build_order_service_receipt_items,
    )

    if session.status == PickupIssueSessionStatusChoices.PAID:
        return None
    if session.status != PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        raise IssueSessionError('Сеанс выдачи не ожидает оплаты.')
    validate_payment_return_url(return_url)
    provider = get_payment_provider(PaymentProviderChoices.YOOKASSA)
    if session.payment and session.payment.provider_payment_id:
        sync_session_payment(session)
    if session.status == PickupIssueSessionStatusChoices.PAID:
        return None
    reconcile_previous_order_payments(session.order, exclude_payment_id=session.payment_id)
    session, created = _reserve_session_payment(session, expected_amount=expected_amount)
    payment = session.payment
    if not created:
        if payment.status == PaymentStatusChoices.PENDING and payment.external_reference.startswith('https://'):
            return payment.external_reference
        if payment.status == PaymentStatusChoices.PAID:
            return None
        raise IssueSessionError('Оплата уже начата. Дождитесь её подтверждения и обновите страницу.')
    taken = list(session.taken_units.select_related('order_item', 'product'))
    if _session_amount(session.order, taken) != payment.amount:
        mark_payment_canceled(payment)
        raise IssueSessionError('Сумма выдачи изменилась. Проверьте состав и повторите оплату.')
    receipt_items = [build_receipt_item(unit) for unit in taken] + build_order_service_receipt_items(session.order)
    try:
        _payment, confirmation_url = send_payment_to_provider(
            payment,
            provider,
            return_url=return_url,
            save_payment_method=save_payment_method,
            receipt_items=receipt_items,
        )
    except PaymentProviderNotConfiguredError:
        mark_payment_canceled(payment)
        raise
    return confirmation_url


def charge_session_with_card(session: PickupIssueSession, card) -> PickupIssueSession:
    """Списывает подсумму сеанса с выбранной привязанной карты клиента"""

    from payment.base import PaymentProviderNotConfiguredError
    from payment.services import mark_payment_canceled, charge_cod_with_saved_card, build_order_service_receipt_items

    if session.status != PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        raise IssueSessionError('Сеанс выдачи не ожидает оплаты.')
    if session.payment and session.payment.provider_payment_id:
        sync_session_payment(session)
    if session.status == PickupIssueSessionStatusChoices.PAID:
        return session
    reconcile_previous_order_payments(session.order, exclude_payment_id=session.payment_id)
    session, created = _reserve_session_payment(session)
    if not created:
        raise IssueSessionError('Оплата уже начата. Дождитесь её подтверждения.')

    taken = list(session.taken_units.select_related('order_item'))
    if _session_amount(session.order, taken) != session.payment.amount:
        mark_payment_canceled(session.payment)
        raise IssueSessionError('Сумма выдачи изменилась. Обновите страницу выдачи.')
    try:
        charge_cod_with_saved_card(
            session.payment,
            card,
            taken,
            extra_amount=_order_service_amount(session.order),
            extra_receipt_items=build_order_service_receipt_items(session.order),
        )
    except PaymentProviderNotConfiguredError:
        mark_payment_canceled(session.payment)
        raise
    session.refresh_from_db(fields=['status'])
    return session


def sync_session_payment(session: PickupIssueSession) -> PickupIssueSession:
    """Перепроверяет связанный платёж и обновляет статус сеанса"""

    from payment.base import get_payment_provider
    from payment.services import apply_provider_payment_state

    if session.order.status == OrderStatusChoices.CANCELED:
        close_canceled_order_sessions(session.order)
        session.refresh_from_db(fields=['status'])
        return session

    payment = session.payment
    if not payment:
        return session

    if payment.status == PaymentStatusChoices.PAID:
        confirm_session_payment(payment)
    elif payment.provider_payment_id:
        provider = get_payment_provider(payment.provider)
        state = provider.fetch_payment(payment.provider_payment_id)
        apply_provider_payment_state(state)
        if payment.status == PaymentStatusChoices.CANCELED and state.status not in {'succeeded', 'canceled'}:
            raise IssueSessionError('ЮKassa ещё проверяет предыдущий платёж. Повторите позже.')
    session.refresh_from_db(fields=['status', 'payment'])
    return session


def confirm_session_payment(payment) -> None:
    """Переводит связанную выдачу в оплаченные после подтверждения суммы"""

    if payment.status != PaymentStatusChoices.PAID or payment.amount != payment.paid_amount:
        return
    if payment.refunds.filter(request_key='late-payment').exists():
        return
    PickupIssueSession.objects.filter(
        order_id=payment.order_id,
        payment=payment,
        amount=payment.paid_amount,
        status=PickupIssueSessionStatusChoices.AWAITING_PAYMENT,
    ).exclude(order__status=OrderStatusChoices.CANCELED).update(
        status=PickupIssueSessionStatusChoices.PAID, updated_at=timezone.now()
    )


def close_canceled_order_sessions(order: Order) -> None:
    """Освобождает ПВЗ при отмене заказа, сохраняя платёж для сверки и возврата"""

    order.issue_sessions.filter(status__in=PICKUP_ISSUE_SESSION_ACTIVE_STATUSES).update(
        status=PickupIssueSessionStatusChoices.CANCELED, updated_at=timezone.now()
    )


@transaction.atomic
def complete_issue(session: PickupIssueSession, *, manager) -> PickupIssueSession:
    """Завершает выдачу: выдаёт забранные единицы, оформляет отказ, завершает заказ"""

    from pickup import services as pickup_services
    from order.services import can_transition, change_order_status
    from fulfillment.models import (
        FulfillmentUnitStatusChoices,
        FULFILLMENT_UNIT_ISSUABLE_STATUSES,
        FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES,
    )
    from fulfillment.services import set_unit_status

    if session.status != PickupIssueSessionStatusChoices.PAID:
        raise IssueSessionError('Оплата сеанса не подтверждена.')
    session = _lock_session(session)
    if session.status == PickupIssueSessionStatusChoices.COMPLETED:
        return session
    if session.status != PickupIssueSessionStatusChoices.PAID:
        raise IssueSessionError('Оплата сеанса не подтверждена.')

    order = session.order
    if order.status == OrderStatusChoices.CANCELED:
        raise IssueSessionError('Заказ отменён.')
    # Сеанс выдачи ПВЗ всегда non-TC, поэтому базовый набор «закрытых» статусов.
    issuable_statuses = FULFILLMENT_UNIT_ISSUABLE_STATUSES
    final_statuses = FULFILLMENT_UNIT_ISSUE_RESOLVED_STATUSES

    taken_units = list(session.taken_units.select_related('order_item'))
    taken_ids = {unit.pk for unit in taken_units}
    # Отказ = всё, что было доступно к выдаче, но не выбрано клиентом
    refused_units = [
        unit for unit in order.fulfillment_units.filter(status__in=issuable_statuses) if unit.pk not in taken_ids
    ]

    for unit in refused_units:
        set_unit_status(
            unit=unit,
            status=FulfillmentUnitStatusChoices.RETURN_PENDING,
            user=manager,
            comment='Отказ клиента при выдаче (ПВЗ)',
        )

    for unit in taken_units:
        set_unit_status(
            unit=unit,
            status=FulfillmentUnitStatusChoices.ISSUED,
            user=manager,
            comment='Выдано сотрудником ПВЗ',
        )
        unit.issued_by = manager
        unit.issued_at = timezone.now()
        unit.save(update_fields=['issued_by', 'issued_at', 'updated_at'])

    if order.network_pickup_point_id:
        pickup_services.accrue_pickup_service_charges(
            order=order, pickup_point=order.network_pickup_point, created_by=manager
        )

    has_remaining = order.fulfillment_units.exclude(status__in=final_statuses).exists()
    if not has_remaining and can_transition(order.status, OrderStatusChoices.COMPLETED):
        change_order_status(order, OrderStatusChoices.COMPLETED, user=manager)

    if taken_ids:
        from order.notifications import notify_seller_order_issued

        order_id = order.pk
        issued_ids = list(taken_ids)
        transaction.on_commit(lambda: notify_seller_order_issued(order_id, issued_ids))

    session.status = PickupIssueSessionStatusChoices.COMPLETED
    session.completed_at = timezone.now()
    session.save(update_fields=['status', 'completed_at', 'updated_at'])

    return session


@transaction.atomic
def cancel_session(session: PickupIssueSession) -> PickupIssueSession:
    """Освобождает ПВЗ, если выдачу можно отменить"""

    from payment.services import PAYMENT_CREATION_RETRY_WINDOW

    closed = {
        PickupIssueSessionStatusChoices.COMPLETED,
        PickupIssueSessionStatusChoices.CANCELED,
        PickupIssueSessionStatusChoices.EXPIRED,
    }
    if session.status in closed:
        return session
    session = _lock_session(session)
    if session.status in closed:
        return session
    if session.order.status == OrderStatusChoices.CANCELED:
        close_canceled_order_sessions(session.order)
        session.refresh_from_db(fields=['status'])
        return session
    if session.status == PickupIssueSessionStatusChoices.PAID:
        raise IssueSessionError('Сеанс уже оплачен — отмена недоступна, завершите выдачу.')
    if session.payment_id:
        _cancel_unsent_payment(session)
    payment = session.payment
    if payment and payment.status != PaymentStatusChoices.CANCELED:
        if (
            not payment.provider_payment_id
            and payment.creation_started_at
            and payment.creation_started_at < timezone.now() - PAYMENT_CREATION_RETRY_WINDOW
        ):
            raise IssueSessionError(f'Сверьте платёж №{payment.pk} с ЮKassa перед отменой выдачи.')
        raise IssueSessionError('Оплата уже начата. Проверьте её статус перед отменой выдачи.')

    session.status = PickupIssueSessionStatusChoices.CANCELED
    session.save(update_fields=['status', 'updated_at'])
    return session
