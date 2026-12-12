"""WebPush и email-уведомления, связанные с событиями заказа.

Все функции должны вызываться через `transaction.on_commit(...)`,
чтобы уведомление ушло только после успешного коммита транзакции.

Точки вызова:
- `notify_customer_order_created` — при создании заказа (place_order)
- `notify_customer_order_confirmed` — при переходе статуса → CONFIRMED
- `notify_customer_order_canceled` — при переходе статуса → CANCELED
- `notify_customer_payment_received` — при получении оплаты
- `notify_pvz_managers_new_order` — при создании заказа с NETWORK_PICKUP_POINT
- `notify_order_arrived_at_pvz` — при переходе статуса → AWAITING_ASSEMBLY
- `notify_ready_for_pickup` — при переходе статуса → READY_FOR_PICKUP
- `notify_order_ready_to_ship` — при переходе статуса → READY_TO_SHIP
- `notify_order_transferred_to_delivery` — при переходе статуса → TRANSFERRED_TO_DELIVERY
- `notify_pvz_managers_tracking_number_changed` — при появлении/изменении трек-номера
- `notify_seller_order_canceled` — при переходе статуса → CANCELED
- `notify_seller_order_issued` — при выдаче заказа покупателю на ПВЗ
- `notify_pvz_managers_supplier_return_created` — при создании акта возврата поставщику
"""

import logging

from django.urls import reverse


logger = logging.getLogger(__name__)


def notify_telegram_order_created(order_id: int) -> None:
    """Отправляет сообщение о новом заказе после фиксации транзакции"""

    try:
        from order.models import Order
        from utils.telegram import send_order_notification

        order = Order.objects.select_related('seller', 'city').filter(pk=order_id).first()
        if order:
            send_order_notification(order)
    except Exception:
        logger.exception('Не удалось отправить заказ %s в Telegram', order_id)


def queue_ready_for_pickup_sms(order_id: int) -> None:
    """Ставит SMS в очередь после фиксации готовности заказа"""

    try:
        from constance import config

        from order.tasks import send_ready_for_pickup_sms_task

        if not (config.SMS_STORE_READY_ENABLED or config.SMS_PICKUP_READY_ENABLED):
            return
        send_ready_for_pickup_sms_task.delay(order_id)
    except Exception:
        logger.exception('Не удалось поставить SMS о готовности заказа %s в очередь', order_id)


def _send_to_user(user, payload: dict) -> None:
    """Поставить WebPush в очередь; ошибки брокера не ломают бизнес-операцию."""
    try:
        from services.webpush.tasks import send_user_push_task

        send_user_push_task.delay(user.pk, payload)
    except Exception:
        logger.exception('Ошибка при постановке WebPush в очередь для пользователя %s', getattr(user, 'pk', user))


def _send_email_to_user(user, *, subject: str, body: str) -> None:
    """Поставить email в очередь; без адреса или при ошибке брокера — просто лог."""

    # TODO: Включить после вёрстки email-шаблонов по нашему дизайну
    return

    email = getattr(user, 'email', '') or ''
    if not email:
        return

    try:
        from order.tasks import send_order_email_task

        send_order_email_task.delay(email, subject, body)
    except Exception:
        logger.exception('Ошибка при постановке email в очередь для пользователя %s', getattr(user, 'pk', user))


def _notify_customer(user, *, title: str, body: str, url: str, tag: str) -> None:
    """Покупателю — оба канала: WebPush (если разрешил) и email (если указан)."""
    _send_to_user(
        user,
        {
            'title': title,
            'body': body,
            'url': url,
            'tag': tag,
            'renotify': True,
            'requireInteraction': True,
            'silent': False,
            'vibrate': [200, 100, 200],
        },
    )
    _send_email_to_user(user, subject=title, body=body)


def _get_seller_users_with_orders_view(seller):
    """Все активные сотрудники продавца с правом ORDERS_VIEW."""
    from seller.models import SellerMembership, SellerMembershipStatusChoices
    from seller.permissions import SellerPermission, has_membership_permission

    users = []
    seen_user_ids = set()
    owner = getattr(seller, 'owner', None)
    if owner and owner.is_active:
        users.append(owner)
        seen_user_ids.add(owner.pk)

    memberships = SellerMembership.objects.filter(
        seller=seller,
        status=SellerMembershipStatusChoices.ACTIVE,
        is_active=True,
        user__is_active=True,
    ).select_related('user')
    for membership in memberships:
        if membership.user_id in seen_user_ids:
            continue
        if has_membership_permission(membership, SellerPermission.ORDERS_VIEW):
            users.append(membership.user)
            seen_user_ids.add(membership.user_id)
    return users


def _get_pvz_users_with_orders_view(pickup_point):
    """Все активные сотрудники ПВЗ с правом ORDERS_VIEW."""
    from pickup.models import PickupPointMembership, PickupPointMembershipStatusChoices
    from pickup.permissions import PickupPointPermission, has_pickup_point_membership_permission

    users = []
    seen_user_ids = set()
    owner = getattr(pickup_point, 'owner', None)
    if owner and owner.is_active:
        users.append(owner)
        seen_user_ids.add(owner.pk)

    memberships = PickupPointMembership.objects.filter(
        pickup_point=pickup_point,
        status=PickupPointMembershipStatusChoices.ACTIVE,
        is_active=True,
        user__is_active=True,
    ).select_related('user')
    for membership in memberships:
        if membership.user_id in seen_user_ids:
            continue
        if has_pickup_point_membership_permission(membership, PickupPointPermission.ORDERS_VIEW):
            users.append(membership.user)
            seen_user_ids.add(membership.user_id)
    return users


def _admin_order_url(order) -> str:
    return f'/admin/order/order/{order.pk}/change/'


def _public_order_url(order) -> str:
    return f'/order/{order.number}/'


def notify_customer_order_created(order_id: int) -> None:
    """Уведомить покупателя об оформлении заказа."""
    from order.models import Order

    try:
        order = Order.objects.select_related('customer', 'seller').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_customer_order_created: order %s not found', order_id)
        return

    _notify_customer(
        order.customer,
        title='Заказ оформлен',
        body=(
            f'Заказ #{order.number} у «{order.seller}» на сумму {order.total_snapshot} руб. оформлен. '
            f'Мы сообщим, когда продавец подтвердит его.'
        ),
        url=_public_order_url(order),
        tag=f'order-{order.pk}-created',
    )
    logger.info('Notified customer about created order #%s', order.number)


def notify_customer_order_confirmed(order_id: int) -> None:
    """Уведомить покупателя о подтверждении заказа."""
    from order.models import Order

    try:
        order = Order.objects.select_related('customer').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_customer_order_confirmed: order %s not found', order_id)
        return

    _notify_customer(
        order.customer,
        title='Заказ подтверждён',
        body=f'Заказ #{order.number} подтверждён и готовится к выполнению',
        url=_public_order_url(order),
        tag=f'order-{order.pk}-confirmed',
    )
    logger.info('Notified customer about confirmed order #%s', order.number)


def notify_customer_order_canceled(order_id: int, *, refunded_amount: int = 0) -> None:
    """Уведомить покупателя об отмене заказа (и возврате денег, если он был)."""
    from order.models import Order

    try:
        order = Order.objects.select_related('customer').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_customer_order_canceled: order %s not found', order_id)
        return

    body = f'Заказ #{order.number} отменён.'
    if refunded_amount > 0:
        body += f' {refunded_amount} руб. вернутся на карту в течение нескольких дней.'

    _notify_customer(
        order.customer,
        title='Заказ отменён',
        body=body,
        url=_public_order_url(order),
        tag=f'order-{order.pk}-canceled',
    )
    logger.info('Notified customer about canceled order #%s', order.number)


def notify_customer_payment_received(payment_id: int) -> None:
    """Уведомить покупателя о полученной оплате"""
    from payment.models import OrderPayment

    try:
        payment = OrderPayment.objects.select_related('order', 'order__customer').get(pk=payment_id)
    except OrderPayment.DoesNotExist:
        logger.warning('notify_customer_payment_received: payment %s not found', payment_id)
        return

    order = payment.order
    _notify_customer(
        order.customer,
        title='Оплата получена',
        body=f'Оплата {payment.paid_amount} руб. по заказу #{order.number} получена',
        url=_public_order_url(order),
        tag=f'order-{order.pk}-paid',
    )
    logger.info('Notified customer about payment for order #%s', order.number)


def notify_pvz_managers_new_order(order_id: int) -> None:
    """Уведомить менеджеров ПВЗ о новом заказе, который к ним едет.

    Вызывается после создания заказа с delivery_method=NETWORK_PICKUP_POINT.
    """
    from order.models import Order

    try:
        order = Order.objects.select_related('network_pickup_point', 'network_pickup_point__owner', 'seller').get(
            pk=order_id
        )
    except Order.DoesNotExist:
        logger.warning('notify_pvz_managers_new_order: order %s not found', order_id)
        return

    if not order.network_pickup_point_id:
        return

    url = _admin_order_url(order)
    payload = {
        'title': 'Новый заказ в ваш ПВЗ',
        'body': f'Заказ #{order.number} от «{order.seller}» будет доставлен в {order.network_pickup_point.name}',
        'url': url,
        'tag': f'pvz-order-{order.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': url,
            'order_id': order.pk,
        },
    }

    users = _get_pvz_users_with_orders_view(order.network_pickup_point)
    for user in users:
        _send_to_user(user, payload)

    logger.info(
        'WebPush: notified %d PVZ managers about order #%s',
        len(users),
        order.number,
    )


def notify_order_arrived_at_pvz(order_id: int) -> None:
    """Уведомить покупателя и продавца, что все товары заказа приехали в ПВЗ."""
    from order.models import Order

    try:
        order = Order.objects.select_related('customer', 'seller', 'seller__owner', 'network_pickup_point').get(
            pk=order_id
        )
    except Order.DoesNotExist:
        logger.warning('notify_order_arrived_at_pvz: order %s not found', order_id)
        return

    pvz_name = order.network_pickup_point.name if order.network_pickup_point_id else 'ПВЗ'
    customer_payload = {
        'title': 'Заказ собран в ПВЗ',
        'body': f'Все товары заказа #{order.number} приехали в {pvz_name}',
        'url': _public_order_url(order),
        'tag': f'order-{order.pk}-arrived',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
    }
    _send_to_user(order.customer, customer_payload)

    seller_payload = {
        'title': 'Заказ полностью приехал в ПВЗ',
        'body': f'Заказ #{order.number}: все товары приняты в {pvz_name}',
        'url': _admin_order_url(order),
        'tag': f'seller-order-{order.pk}-arrived',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': _admin_order_url(order),
            'order_id': order.pk,
        },
    }
    users = _get_seller_users_with_orders_view(order.seller)
    for user in users:
        _send_to_user(user, seller_payload)

    logger.info(
        'WebPush: sent arrived_at_pvz notifications for order #%s to %d seller users',
        order.number,
        len(users),
    )


def notify_ready_for_pickup(order_id: int) -> None:
    """Уведомить покупателя и продавца о готовности заказа к выдаче."""
    from order.models import Order

    try:
        order = Order.objects.select_related('customer', 'seller', 'seller__owner', 'network_pickup_point').get(
            pk=order_id
        )
    except Order.DoesNotExist:
        logger.warning('notify_ready_for_pickup: order %s not found', order_id)
        return

    # Покупателю
    pvz_name = order.network_pickup_point.name if order.network_pickup_point_id else 'ПВЗ'
    customer_payload = {
        'title': 'Ваш заказ готов к получению',
        'body': f'Заказ #{order.number} ожидает вас в {pvz_name}',
        'url': _public_order_url(order),
        'tag': f'order-{order.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
    }
    _send_to_user(order.customer, customer_payload)

    # Продавцу
    seller_payload = {
        'title': 'Заказ готов к выдаче',
        'body': f'Заказ #{order.number} передан в ПВЗ и ожидает клиента',
        'url': _admin_order_url(order),
        'tag': f'pvz-order-{order.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': _admin_order_url(order),
            'order_id': order.pk,
        },
    }
    for user in _get_seller_users_with_orders_view(order.seller):
        _send_to_user(user, seller_payload)

    logger.info('WebPush: sent ready_for_pickup notifications for order #%s', order.number)


def notify_order_ready_to_ship(order_id: int) -> None:
    """Уведомить покупателя и продавца, что заказ укомплектован для доставки."""
    from order.models import Order, CARRIER_DELIVERY_METHODS

    try:
        order = Order.objects.select_related('customer', 'seller', 'seller__owner').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_order_ready_to_ship: order %s not found', order_id)
        return

    if order.delivery_method not in CARRIER_DELIVERY_METHODS:
        return

    customer_payload = {
        'title': 'Заказ укомплектован',
        'body': f'Заказ #{order.number} готовится к передаче в доставку',
        'url': _public_order_url(order),
        'tag': f'order-{order.pk}-ready-to-ship',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
    }
    _send_to_user(order.customer, customer_payload)

    seller_payload = {
        'title': 'Заказ собран для доставки',
        'body': f'Заказ #{order.number} укомплектован для отправки',
        'url': _admin_order_url(order),
        'tag': f'seller-order-{order.pk}-ready-to-ship',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': _admin_order_url(order),
            'order_id': order.pk,
        },
    }
    users = _get_seller_users_with_orders_view(order.seller)
    for user in users:
        _send_to_user(user, seller_payload)

    logger.info(
        'WebPush: sent ready_to_ship notifications for order #%s to %d seller users',
        order.number,
        len(users),
    )


def notify_order_transferred_to_delivery(order_id: int) -> None:
    """Уведомить покупателя, что заказ передан в доставку."""
    from order.models import Order, CARRIER_DELIVERY_METHODS

    try:
        order = Order.objects.select_related('customer').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_order_transferred_to_delivery: order %s not found', order_id)
        return

    if order.delivery_method not in CARRIER_DELIVERY_METHODS:
        return

    tracking = f' Трек-номер: {order.tracking_number}.' if order.tracking_number else ''
    payload = {
        'title': 'Заказ передан в доставку',
        'body': f'Заказ #{order.number} передан перевозчику.{tracking}',
        'url': _public_order_url(order),
        'tag': f'order-{order.pk}-delivery',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
    }
    _send_to_user(order.customer, payload)

    logger.info('WebPush: sent transferred_to_delivery notification for order #%s', order.number)


def notify_pvz_managers_tracking_number_changed(order_id: int) -> None:
    """Уведомить менеджеров сетевого ПВЗ о новом/изменённом трек-номере."""
    from order.models import Order

    try:
        order = Order.objects.select_related('network_pickup_point', 'network_pickup_point__owner').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_pvz_managers_tracking_number_changed: order %s not found', order_id)
        return

    if not order.network_pickup_point_id or not order.tracking_number:
        return

    url = _admin_order_url(order)
    payload = {
        'title': 'У заказа появился трек-номер',
        'body': f'Заказ #{order.number}: трек-номер {order.tracking_number}',
        'url': url,
        'tag': f'pvz-order-{order.pk}-tracking',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': url,
            'order_id': order.pk,
        },
    }

    users = _get_pvz_users_with_orders_view(order.network_pickup_point)
    for user in users:
        _send_to_user(user, payload)

    logger.info(
        'WebPush: notified %d PVZ managers about tracking number for order #%s',
        len(users),
        order.number,
    )


def notify_seller_order_canceled(order_id: int) -> None:
    """Уведомить продавца об отмене заказа."""
    from order.models import Order

    try:
        order = Order.objects.select_related('seller', 'seller__owner').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_seller_order_canceled: order %s not found', order_id)
        return

    payload = {
        'title': 'Заказ отменён',
        'body': f'Заказ #{order.number} отменён',
        'url': _admin_order_url(order),
        'tag': f'seller-order-{order.pk}-canceled',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': _admin_order_url(order),
            'order_id': order.pk,
        },
    }

    users = _get_seller_users_with_orders_view(order.seller)
    for user in users:
        _send_to_user(user, payload)

    logger.info('WebPush: notified %d seller users about canceled order #%s', len(users), order.number)


def notify_seller_order_issued(order_id: int, issued_unit_ids: list[int]) -> None:
    """Уведомить продавца о выдаче его товара покупателю.

    Args:
        order_id: pk заказа.
        issued_unit_ids: список pk FulfillmentUnit, которые только что выданы.
    """
    from order.models import Order, CARRIER_DELIVERY_METHODS
    from fulfillment.models import FulfillmentUnit

    try:
        order = Order.objects.select_related('customer', 'seller', 'seller__owner').get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning('notify_seller_order_issued: order %s not found', order_id)
        return

    units = FulfillmentUnit.objects.filter(pk__in=issued_unit_ids).select_related('product')
    product_names = ', '.join(str(u.product) for u in units[:3])
    if units.count() > 3:
        product_names += f' и ещё {units.count() - 3} поз.'

    customer_name = order.customer.get_full_name() or order.customer.username

    is_delivery = order.delivery_method in CARRIER_DELIVERY_METHODS
    title = 'Заказ передан в доставку' if is_delivery else 'Заказ выдан покупателю'
    details = f'передан в доставку для {customer_name}' if is_delivery else f'выдан {customer_name}'

    payload = {
        'title': title,
        'body': f'Заказ #{order.number}: {product_names} — {details}',
        'url': _admin_order_url(order),
        'tag': f'order-{order.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': _admin_order_url(order),
            'order_id': order.pk,
        },
    }

    users = _get_seller_users_with_orders_view(order.seller)
    for user in users:
        _send_to_user(user, payload)

    logger.info(
        'WebPush: notified %d seller users about issued order #%s (%d units)',
        len(users),
        order.number,
        len(issued_unit_ids),
    )


def notify_pvz_managers_supplier_return_created(supplier_return_id: int) -> None:
    """Уведомить менеджеров ПВЗ о новом акте возврата поставщику."""
    from fulfillment.models import SupplierReturn

    try:
        supplier_return = SupplierReturn.objects.select_related('pickup_point', 'pickup_point__owner', 'warehouse').get(
            pk=supplier_return_id
        )
    except SupplierReturn.DoesNotExist:
        logger.warning('notify_pvz_managers_supplier_return_created: supplier return %s not found', supplier_return_id)
        return

    if not supplier_return.pickup_point_id:
        return

    url = (
        f'{reverse("admin:fulfillment_fulfillmentunit_supplier_returns")}'
        f'?pickup_point={supplier_return.pickup_point_id}'
    )
    units_count = supplier_return.units.count()
    payload = {
        'title': 'Новый возврат поставщику',
        'body': f'Возврат #{supplier_return.pk}: {units_count} поз. для «{supplier_return.warehouse}»',
        'url': url,
        'tag': f'supplier-return-{supplier_return.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {
            'url': url,
            'supplier_return_id': supplier_return.pk,
        },
    }

    users = _get_pvz_users_with_orders_view(supplier_return.pickup_point)
    for user in users:
        _send_to_user(user, payload)

    logger.info(
        'WebPush: notified %d PVZ managers about supplier return #%s',
        len(users),
        supplier_return.pk,
    )
