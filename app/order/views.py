from datetime import time
from collections import Counter

from django.conf import settings
from django.urls import reverse
from django.db.models import Prefetch
from django.shortcuts import redirect
from django.core.exceptions import ValidationError
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from constance import config

from pickup import issue_services
from payment import services as payment_services
from payment.base import PaymentProviderError, PaymentProviderNotConfiguredError
from pickup.models import PickupIssueSessionStatusChoices
from catalog.models import Picture
from common.choices import WeekdayChoices
from payment.models import PaymentProviderChoices
from utils.map_links import pickup_map_links
from common.ratelimit import rate_limit
from seo.frontend_urls import product_path

from .models import Order, OrderStatusChoices, DeliveryTypeChoices, OrderItemStatusChoices
from .services import get_public_order


DEFAULT_SUPPORT_PHONE = '+79292153937'
_WEEKDAY_SHORT_NAMES = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')


def _get_public_order(order_id: int) -> Order | None:
    queryset = Order.objects.select_related(
        'city', 'store', 'network_pickup_point', 'carrier_pickup_point'
    ).prefetch_related(
        'payments',
        Prefetch(
            'items__product__pictures',
            queryset=Picture.objects.order_by('sort_order'),
        ),
    )
    return get_public_order(order_id, queryset=queryset)


def _build_public_items(order: Order, session=None) -> list[dict]:
    order_items = order.items.exclude(status=OrderItemStatusChoices.REJECTED)
    quantities = None
    if session is not None:
        quantities = Counter(session.taken_units.values_list('order_item_id', flat=True))
        order_items = order.items.filter(pk__in=quantities)
    items = []
    for item in order_items.select_related('product', 'product__brand'):
        product = item.product
        quantity = item.quantity if quantities is None else quantities[item.pk]
        items.append(
            {
                'name': product.name,
                'product_url': product_path(product) if product.is_active else '',
                'brand': product.brand.name if product.brand_id else '',
                'sku': product.sku,
                'oem': ', '.join(product.effective_oem_codes),
                'quantity': quantity,
                'original_price': item.retail_price_snapshot,
                'discount': item.discount_snapshot,
                'price': item.unit_price_after_discount,
                'amount': item.unit_price_after_discount * quantity,
                'images': [picture.image.url for picture in product.pictures.all()],
            }
        )
    return items


def _pickup_destination(order: Order):
    if order.delivery_method == DeliveryTypeChoices.PICKUP_POINT:
        return order.store
    if order.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT:
        return order.network_pickup_point
    if order.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY:
        return order.carrier_pickup_point
    return None


def _weekday_range(start: int, end: int) -> str:
    if start == WeekdayChoices.MONDAY and end == WeekdayChoices.SUNDAY:
        return 'Ежедневно'
    if start == end:
        return WeekdayChoices(start).label
    return f'{_WEEKDAY_SHORT_NAMES[start - 1]}–{_WEEKDAY_SHORT_NAMES[end - 1]}'


def _pickup_schedule(destination) -> list[tuple[str, tuple[time, time] | None]]:
    """Группирует соседние дни с одинаковыми часами работы"""
    groups: list[tuple[int, int, tuple[time, time] | None]] = []
    for hours in destination.working_hours.order_by('weekday'):
        if hours.is_closed:
            interval = None
        elif hours.opens_at is not None and hours.closes_at is not None:
            interval = (hours.opens_at, hours.closes_at)
        else:
            continue

        if groups and groups[-1][1] + 1 == hours.weekday and groups[-1][2] == interval:
            groups[-1] = (groups[-1][0], hours.weekday, interval)
        else:
            groups.append((hours.weekday, hours.weekday, interval))
    return [(_weekday_range(start, end), interval) for start, end, interval in groups]


def _order_city_display(order: Order) -> str:
    return str(order.city)


def _site_url(path: str = '') -> str:
    return f'https://{settings.DOMAIN}{path}'


def _phone_href(phone: str | None) -> str:
    return ''.join(char for char in phone or '' if char == '+' or char.isdigit())


def _legal_context() -> dict:
    support_phone = config.CONTACT_PHONE or DEFAULT_SUPPORT_PHONE
    return {
        'privacy_url': _site_url('/privacy'),
        'terms_url': _site_url('/terms'),
        'company_name': 'ООО «ДВИГ.РУ»',
        'company_ogrn': '1252500023346',
        'company_inn': '2508152896',
        'company_address': '692910, Приморский край, г Находка, тер. снт Зеленый Сад, Строительная ул, д. 46',
        'support_email': f'help@{settings.DOMAIN}',
        'support_phone': support_phone,
        'support_phone_href': _phone_href(support_phone),
    }


@rate_limit(key='public_order_page', limit=300, window=86400)
@require_http_methods(['GET', 'POST'])
def public_order_page(request, order_id: int):
    """Показывает публичную карточку заказа или активной выдачи и создаёт ссылку оплаты"""

    order = _get_public_order(order_id)
    if order is None:
        return TemplateResponse(request, 'order/public_detail.html', {'order': None, **_legal_context()}, status=404)

    session = issue_services.get_session_for_order(order)
    if session is not None:
        session = issue_services.refresh_session_amount(session)
    amount = session.amount if session is not None else order.total_snapshot
    payments = list(order.payments.all())
    paid_amount = sum(item.paid_amount for item in payments)
    refunded_amount = sum(item.refunded_amount for item in payments)
    is_canceled = order.status == OrderStatusChoices.CANCELED
    can_pay = not is_canceled and order.delivery_quote_confirmed and amount > 0 and not paid_amount
    if session is not None:
        can_pay = can_pay and session.status == PickupIssueSessionStatusChoices.AWAITING_PAYMENT
    error = ''

    if request.method == 'POST' and can_pay:
        try:
            confirmation_url = _public_payment_link(request, order, session)
            if confirmation_url:
                return redirect(confirmation_url)
            return redirect('public_order_page', order.number)
        except PaymentProviderNotConfiguredError:
            error = 'Онлайн-оплата временно недоступна.'
        except PaymentProviderError:
            error = 'Платёжный сервис недоступен, попробуйте позже.'
        except issue_services.IssueSessionError as exc:
            error = ' '.join(exc.messages)
        except ValidationError:
            if session is None and issue_services.get_session_for_order(order) is not None:
                return redirect('public_order_page', order.number)
            error = 'Оплата сейчас недоступна. Обратитесь в поддержку.'
        except Exception:
            error = 'Не удалось создать платёж.'

    pickup_destination = _pickup_destination(order)
    pickup_address = pickup_destination.address if pickup_destination is not None else ''
    receiving_address = pickup_address or order.delivery_address or ''
    is_store_or_network_pickup = order.delivery_method in (
        DeliveryTypeChoices.PICKUP_POINT,
        DeliveryTypeChoices.NETWORK_PICKUP_POINT,
    )
    map_links = {}
    pickup_working_hours = []
    if pickup_destination is not None and not is_canceled:
        map_links = pickup_map_links(pickup_destination.location, address=receiving_address, city=order.city.name)
        if is_store_or_network_pickup:
            pickup_working_hours = _pickup_schedule(pickup_destination)
    context = {
        'order': order,
        'items': _build_public_items(order, session),
        'session': session,
        'service_items': order.service_fee_items,
        'is_canceled': is_canceled,
        'can_pay': can_pay,
        'paid_amount': paid_amount,
        'refunded_amount': refunded_amount,
        'amount': amount,
        'receiving_address': receiving_address,
        'pickup_map_links': map_links,
        'pickup_working_hours': pickup_working_hours,
        'order_city_display': _order_city_display(order),
        'show_pickup_barcode_hint': order.status == OrderStatusChoices.READY_FOR_PICKUP and is_store_or_network_pickup,
        'error': error,
        **_legal_context(),
    }
    return TemplateResponse(request, 'order/public_detail.html', context)


def _public_payment_link(request, order, session) -> str | None:
    session_id = str(session.pk) if session is not None else ''
    if request.POST.get('issue_session', '') != session_id:
        raise issue_services.IssueSessionError('Состав заказа изменился. Проверьте товары и сумму перед оплатой.')
    return_url = request.build_absolute_uri(reverse('public_order_page', args=(order.number,)))
    if session is not None:
        return issue_services.create_session_payment_link(
            session, return_url=return_url, expected_amount=request.POST.get('issue_amount', '')
        )
    _payment, confirmation_url = payment_services.create_payment_for_order(
        order=order, provider=PaymentProviderChoices.YOOKASSA, return_url=return_url, save_payment_method=False
    )
    return confirmation_url
