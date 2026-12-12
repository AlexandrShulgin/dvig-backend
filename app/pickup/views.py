"""Публичные страницы ПВЗ (оплата при выдаче по QR/NFC-наклейке).

Наклейка на стойке ведёт на статический `/pvz/{pickup_point_id}`. Динамику даёт
активный сеанс выдачи: пока менеджер не привязал заказ — экран ожидания, после —
состав заказа, сумма и оплата. Показываем только публично-безопасные данные
(номер заказа, позиции, сумма) — без ФИО/телефона клиента.
"""

from contextlib import suppress

from django.conf import settings
from django.http import Http404
from django.urls import reverse
from django.contrib import messages
from django.db.models import Prefetch
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_POST, require_safe

from constance import config

from catalog.models import Picture
from common.ratelimit import rate_limit
from seo.frontend_urls import product_path
from fulfillment.models import FulfillmentUnitStatusChoices

from . import issue_services
from .models import PickupPoint, PickupIssueSessionStatusChoices


_ISSUABLE_STATUSES = (
    FulfillmentUnitStatusChoices.CREATED,
    FulfillmentUnitStatusChoices.IN_TRANSIT,
    FulfillmentUnitStatusChoices.DELIVERED,
)

DEFAULT_SUPPORT_PHONE = '+79292153937'
PAYMENT_NOT_CONFIGURED_ERROR = 'Онлайн-оплата временно недоступна.'
PAYMENT_PROVIDER_ERROR = 'Платёжный сервис недоступен, попробуйте позже.'


def _order_frontend_url(order) -> str:
    """Страница заказа клиента (фронтенд) - куда уводим после оплаты"""

    return f'https://{settings.DOMAIN}/order/{order.number}'


def _site_url(path: str = '') -> str:
    return f'https://{settings.DOMAIN}{path}'


def _phone_href(phone: str | None) -> str:
    return ''.join(char for char in phone or '' if char == '+' or char.isdigit())


def _pop_error_message(request) -> str:
    for message in messages.get_messages(request):
        if message.level == messages.ERROR:
            return str(message)
    return ''


def _get_active_pickup_point(pickup_point_id: int) -> PickupPoint:
    pickup_point = PickupPoint.objects.filter(pk=pickup_point_id, is_active=True).first()
    if pickup_point is None:
        raise Http404
    return pickup_point


def _build_items(session) -> list[dict]:
    """Состав активного сеанса: позиции с фото, брендом, артикулом, OEM и флагом «забирает»"""

    order = session.order
    taken_ids = set(session.taken_units.values_list('pk', flat=True))

    units = (
        order.fulfillment_units.filter(status__in=_ISSUABLE_STATUSES)
        .select_related('product', 'product__brand', 'order_item')
        .prefetch_related(Prefetch('product__pictures', queryset=Picture.objects.order_by('sort_order')))
        .order_by('order_item', 'unit_number')
    )

    items = []
    for unit in units:
        product = unit.product
        items.append(
            {
                'name': product.name,
                'product_url': product_path(product) if product.is_active else '',
                'brand': product.brand.name if product.brand_id else '',
                'sku': product.sku,
                'oem': ', '.join(product.effective_oem_codes),
                'images': [picture.image.url for picture in product.pictures.all()],
                'unit_number': unit.unit_number,
                'original_amount': unit.order_item.retail_price_snapshot,
                'discount': unit.order_item.discount_snapshot,
                'amount': unit.retail_amount,
                'taken': unit.pk in taken_ids,
            }
        )
    return items


@rate_limit(key='pvz_page', limit=300, window=86400)
@require_safe
def pvz_page(request, pickup_point_id: int):
    """Публичная страница ПВЗ: ожидание заказа или состав+оплата активного сеанса"""

    pickup_point = _get_active_pickup_point(pickup_point_id)
    session = issue_services.get_active_session(pickup_point)
    if session is not None:
        # Клиент вернулся со страницы оплаты ЮKassa на этот же экран —
        # перепроверяем платёж, чтобы сразу показать статус «Оплата получена».
        if (
            session.status == PickupIssueSessionStatusChoices.AWAITING_PAYMENT
            and session.payment_id
            and session.payment.provider_payment_id
        ):
            from payment.base import PaymentProviderError

            with suppress(PaymentProviderError, issue_services.IssueSessionError):
                issue_services.sync_session_payment(session)
            session.refresh_from_db(fields=['status'])
        session = issue_services.refresh_session_amount(session)
    support_phone = config.CONTACT_PHONE or DEFAULT_SUPPORT_PHONE

    context = {
        'pickup_point': pickup_point,
        'session': session,
        'refresh_url': reverse('pvz_page', args=(pickup_point_id,)),
        'catalog_url': 'https://baza.drom.ru/user/dvigru/sell_spare_parts/',  # _site_url('/'),
        'privacy_url': _site_url('/privacy'),
        'terms_url': _site_url('/terms'),
        'company_name': 'ООО «ДВИГ.РУ»',
        'company_ogrn': '1252500023346',
        'company_inn': '2508152896',
        'company_address': '692910, Приморский край, г Находка, тер. снт Зеленый Сад, Строительная ул, д. 46',
        'support_email': f'help@{settings.DOMAIN}',
        'support_phone': support_phone,
        'support_phone_href': _phone_href(support_phone),
        'error': _pop_error_message(request),
    }

    if session is None:
        return TemplateResponse(request, 'pickup/pvz.html', context)

    context.update(
        {
            'order': session.order,
            'items': _build_items(session),
            'service_items': session.order.service_fee_items,
            'amount': session.amount,
            'is_paid': session.status == PickupIssueSessionStatusChoices.PAID,
            'order_url': _order_frontend_url(session.order),
            'pay_url': reverse('pvz_pay', args=(pickup_point_id,)),
        }
    )
    return TemplateResponse(request, 'pickup/pvz.html', context)


@rate_limit(key='pvz_pay', limit=300, window=86400)
@require_POST
def pvz_pay(request, pickup_point_id: int):
    """Сверяет прежний платёж и уводит клиента на оплату (новую ссылку при необходимости)"""

    from payment.base import PaymentProviderError, PaymentProviderNotConfiguredError

    pickup_point = _get_active_pickup_point(pickup_point_id)
    page_url = reverse('pvz_page', args=(pickup_point_id,))

    session = issue_services.get_active_session(pickup_point)
    if session is None:
        return redirect(page_url)
    if request.POST.get('issue_session') != str(session.pk):
        messages.error(request, 'Выдача изменилась. Проверьте заказ и сумму перед оплатой.')
        return redirect(page_url)

    if session.status == PickupIssueSessionStatusChoices.PAID:
        return redirect(_order_frontend_url(session.order))
    if session.status != PickupIssueSessionStatusChoices.AWAITING_PAYMENT:
        return redirect(page_url)

    try:
        confirmation_url = issue_services.create_session_payment_link(
            session,
            # TODO: вернуть request.POST.get('save_card') == 'on', когда YooKassa подключит recurring payments
            save_payment_method=False,
            return_url=request.build_absolute_uri(page_url),
            expected_amount=request.POST.get('issue_amount', ''),
        )
    except PaymentProviderNotConfiguredError:
        messages.error(request, PAYMENT_NOT_CONFIGURED_ERROR)
        return redirect(page_url)
    except PaymentProviderError:
        messages.error(request, PAYMENT_PROVIDER_ERROR)
        return redirect(page_url)
    except issue_services.IssueSessionError as exc:
        messages.error(request, ' '.join(exc.messages))
        return redirect(page_url)

    return redirect(confirmation_url or page_url)


@rate_limit(key='pvz_return', limit=300, window=86400)
@require_safe
def pvz_return(request, pickup_point_id: int):  # noqa: ARG001
    """Возврат из ЮKassa: на заказ уводим только после подтверждённой оплаты"""

    from payment.base import PaymentProviderError

    pickup_point = _get_active_pickup_point(pickup_point_id)
    page_url = reverse('pvz_page', args=(pickup_point_id,))

    session = issue_services.get_active_session(pickup_point)
    if session is None:
        return redirect(page_url)

    if session.payment_id and session.payment.provider_payment_id:
        with suppress(PaymentProviderError, issue_services.IssueSessionError):
            issue_services.sync_session_payment(session)
        session.refresh_from_db(fields=['status'])

    if session.status == PickupIssueSessionStatusChoices.PAID:
        return redirect(_order_frontend_url(session.order))

    return redirect(page_url)
