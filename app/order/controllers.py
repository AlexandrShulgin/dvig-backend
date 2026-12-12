import logging

from django.db import transaction
from django.http import Http404, HttpResponse
from django.db.models import Count, Prefetch
from django.core.exceptions import ValidationError

from geo.models import City
from core.models import CartItem
from common.locks import redis_lock, LockNotAcquiredError
from core.services import shopping
from pickup.models import PickupPoint
from seller.models import Store, Seller
from utils.barcode import code128_svg
from catalog.models import Picture, ProductStock
from payment.models import OrderPayment
from transport_companies.choices import get_transport_company_choices
from transport_companies.common.models import CarrierPickupPoint

from . import services
from .models import (
    Order,
    OrderItem,
    OrderStatusChoices,
    DeliveryTypeChoices,
    CARRIER_DELIVERY_METHODS,
)
from .pricing import pickup_price, seller_service_prices
from .schemas import (
    CheckoutInput,
    OrderCancelInput,
    OrderDetailSchema,
    OrderListPageSchema,
    CheckoutResultSchema,
    CheckoutPreviewSchema,
    DeliveryEstimateInput,
    DeliveryOptionsSchema,
    ChangePickupPointInput,
)
from .receiving import is_direct_pickup, common_pickup_points, validate_pickup_destination, validate_carrier_destination
from .receiving_schemas import ReceivingOptionsInput, ReceivingOptionsSchema

from ninja_extra import route, api_controller
from ninja.errors import HttpError
from ninja.security import django_auth
from ninja.pagination import CursorPagination


# Курсорный пагинатор списка заказов (создаётся один раз, используется только на чтение)
_ORDERS_PAGINATOR = CursorPagination(ordering=('-id',), page_size=20, max_page_size=100)

#: Статусы, из которых покупатель может отменить заказ самостоятельно.
#: Дальше заказ уже в работе (сборка/доставка) — отмена только через поддержку.
CUSTOMER_CANCELABLE_STATUSES = frozenset({OrderStatusChoices.NEW, OrderStatusChoices.CONFIRMED})

#: Описание способов доставки для чекаута: какие поля CheckoutInput обязательны
DELIVERY_METHOD_REQUIREMENTS: dict[str, dict] = {
    DeliveryTypeChoices.PICKUP_POINT: {
        'requires': ['store_id'],
        'note': 'Доступен только для товаров одного продавца',
    },
    DeliveryTypeChoices.NETWORK_PICKUP_POINT: {
        'requires': ['network_pickup_point_id'],
        'note': None,
    },
    DeliveryTypeChoices.TRANSPORT_COMPANY: {
        'requires': ['transport_company_code', 'carrier_pickup_point_id'],
        'note': 'Пункт СДЭК или Деловых Линий',
    },
    DeliveryTypeChoices.CITY_COURIER: {
        'requires': ['transport_company_code', 'delivery_address'],
        'note': None,
    },
}


logger = logging.getLogger(__name__)


@api_controller('order', tags=['orders'])
class OrderBarcodeController:
    @route.get(
        '/{int:order_id}/barcode.svg',
        summary='Штрихкод заказа',
        url_name='public_order_barcode',
        auth=None,
        openapi_extra={'responses': {200: {'content': {'image/svg+xml': {'schema': {'type': 'string'}}}}}},
    )
    def get_barcode(self, request, order_id: int, include_number: bool = True):
        order = services.get_public_order(order_id, queryset=Order.objects.only('number'))
        if order is None:
            raise Http404('Заказ не найден')
        return HttpResponse(code128_svg(order.number, include_number=include_number), content_type='image/svg+xml')

    @route.generic('/{int:order_id}/barcode.svg', methods=['HEAD'], auth=None, include_in_schema=False)
    def head_barcode(self, request, order_id: int, include_number: bool = True):
        return self.get_barcode(request, order_id, include_number=include_number)


def _get_or_404(model, pk, message: str):
    instance = model.objects.filter(pk=pk, is_active=True).first()
    if instance is None:
        raise HttpError(status_code=404, message=message)
    return instance


def _validation_error_message(error: ValidationError) -> str:
    return '; '.join(error.messages)


def _checkout_carrier_point(data, city):
    if not data.carrier_pickup_point_id:
        raise HttpError(400, 'Выберите пункт СДЭК или Деловых Линий')
    point = _get_or_404(CarrierPickupPoint, data.carrier_pickup_point_id, 'ПВЗ перевозчика не найден')
    try:
        validate_carrier_destination(point, city=city, carrier_code=data.transport_company_code)
    except ValidationError as error:
        raise HttpError(400, _validation_error_message(error)) from error
    return point


def _validate_checkout_fields(data):
    """Разделяет выбор магазина, сетевого ПВЗ и пункта перевозчика в публичном оформлении"""
    if data.delivery_address or data.delivery_method == 'city_courier':
        raise HttpError(400, 'Курьерская доставка пока недоступна')
    required = {
        'pickup_point': ('store_id',),
        'network_pickup_point': ('network_pickup_point_id',),
        'transport_company': ('transport_company_code', 'carrier_pickup_point_id'),
    }
    if data.delivery_method not in required:
        raise HttpError(400, 'Неизвестный способ получения')
    fields = required[data.delivery_method]
    if any(not getattr(data, field) for field in fields):
        raise HttpError(400, 'Выберите пункт получения')
    all_fields = ('store_id', 'network_pickup_point_id', 'transport_company_code', 'carrier_pickup_point_id')
    if any(getattr(data, field) for field in all_fields if field not in fields):
        raise HttpError(400, 'Параметры точки не соответствуют способу получения')


@api_controller('orders', tags=['orders'])
class OrderController:
    """Оформление и просмотр заказов"""

    @route.post('/pickup-point', response=CheckoutResultSchema, auth=django_auth)
    def change_pickup_point(self, request, data: ChangePickupPointInput):
        """Меняет ПВЗ всех переданных заказов атомарно до подтверждения и оплаты"""
        try:
            orders = services.change_pickup_point(customer=request.user, **data.model_dump())
        except ValidationError as error:
            raise HttpError(400, _validation_error_message(error)) from error
        return {'orders': orders}

    @route.post('/receiving-options', response=ReceivingOptionsSchema)
    def receiving_options(self, request, data: ReceivingOptionsInput):
        """Возвращает способы и общие точки получения для явного списка товаров и количеств"""

        city = _get_or_404(City, data.city_id, 'Город не найден')
        quantities = {}
        for item in data.items:
            quantities[item.stock_item_id] = quantities.get(item.stock_item_id, 0) + item.quantity
        stocks = list(
            ProductStock.objects.available()
            .filter(pk__in=quantities)
            .select_related('product', 'warehouse__seller_branch')
        )
        if len(stocks) != len(quantities) or any(stock.available_qty < quantities[stock.pk] for stock in stocks):
            raise HttpError(400, 'Выбранные предложения недоступны в нужном количестве')
        points = common_pickup_points(stocks, city_id=city.pk)
        from .delivery import pickup_estimates

        estimates = pickup_estimates(stocks, city=city, points=points)
        direct_stores = [store for store in points['stores'] if all(is_direct_pickup(s, store) for s in stocks)]
        transfer_stores = [store for store in points['stores'] if store not in direct_stores]
        carrier_codes = set(
            CarrierPickupPoint.objects.filter(
                city_id=city.pk,
                is_active=True,
                is_handout=True,
                location__isnull=False,
                carrier_code__in=('cdek', 'dellin'),
            ).values_list('carrier_code', flat=True)
        )
        remote = any(
            stock.warehouse.seller_branch_id and stock.warehouse.seller_branch.city_id != city.pk for stock in stocks
        )
        methods = []
        if direct_stores:
            methods.append(
                {
                    'code': 'pickup_point',
                    'name': 'Самовывоз',
                    **estimates['methods'].get('pickup_point', {}),
                    'status': 'available',
                    'map_carriers': ['cdek'],
                    'price': min(store.pickup_price for store in direct_stores),
                }
            )
        if transfer_stores or points['network_pickup_points']:
            methods.append(
                {
                    'code': 'network_pickup_point',
                    'name': 'В пункт выдачи',
                    **estimates['methods'].get('network_pickup_point', {}),
                    'status': 'available',
                    'map_carriers': ['cdek'],
                    'price': min(point.pickup_price for point in [*transfer_stores, *points['network_pickup_points']]),
                }
            )
        if remote:
            for code, name, carriers in (
                ('cdek', 'В пункт СДЭК', ['cdek']),
                ('dellin', 'Деловые Линии', ['cdek', 'dellin']),
            ):
                if code in carrier_codes:
                    methods.append(
                        {
                            'code': code,
                            'name': name,
                            'status': 'needs_details',
                            'map_carriers': carriers,
                            'delivery_time': 'от 1 дня',
                            'price_type': 'carrier_tariff',
                        }
                    )
        return {
            'city_id': city.pk,
            'methods': methods,
            'stores': [
                {
                    'id': point.pk,
                    'name': point.name,
                    'address': point.address,
                    'city': point.seller_branch.city,
                    'location': point.location,
                    'requires_transfer': any(not is_direct_pickup(stock, point) for stock in stocks),
                    'delivery_method': 'pickup_point',
                    'pickup_price': point.pickup_price,
                    **estimates['stores'][point.pk],
                }
                for point in points['stores']
            ],
            'network_pickup_points': [
                {
                    'id': point.pk,
                    'name': point.name,
                    'address': point.address,
                    'city': point.city,
                    'location': point.location,
                    'requires_transfer': True,
                    'delivery_method': 'network_pickup_point',
                    'pickup_price': point.pickup_price,
                    **estimates['network_pickup_points'][point.pk],
                }
                for point in points['network_pickup_points']
            ],
        }

    @route.get(
        path='/delivery-options',
        summary='Доступные способы доставки',
        response=DeliveryOptionsSchema,
    )
    def get_delivery_options(self, request, city_id: int | None = None):
        """Справочник для экрана оформления: способы доставки и транспортные компании.

        Доступность для выбранных остатков проверяет POST /orders/receiving-options.
        Этот endpoint остаётся справочником способов и обязательных полей.

        `methods[]`: `{code, name, requires[], note}` — requires перечисляет поля
        CheckoutInput, обязательные для этого способа:

        - `pickup_point` → `store_id` (самовывоз из магазина продавца; работает только
          если в корзине товары одного продавца — см. note);
        - `network_pickup_point` → `network_pickup_point_id` (сетевой ПВЗ);
        - `transport_company` → `transport_company_code` + `carrier_pickup_point_id`.

        `transport_companies[]`: `{code, name}` — значения для transport_company_code.

        С `city_id` дополнительно возвращает `stores_count` и `pickup_points_count`
        в городе. Реальную доступность точек для товаров возвращает receiving-options.
        """

        methods = [
            {
                'code': method,
                'name': DeliveryTypeChoices(method).label,
                'requires': params['requires'],
                'note': params['note'],
            }
            for method, params in DELIVERY_METHOD_REQUIREMENTS.items()
            if method != DeliveryTypeChoices.CITY_COURIER
        ]
        transport_companies = [
            {'code': code, 'name': name} for code, name in get_transport_company_choices() if code in ('cdek', 'dellin')
        ]

        stores_count = None
        pickup_points_count = None
        if city_id is not None:
            stores_count = Store.objects.filter(is_active=True, seller_branch__city_id=city_id).count()
            pickup_points_count = PickupPoint.objects.filter(is_active=True, city_id=city_id).count()

        return {
            'methods': methods,
            'transport_companies': transport_companies,
            'stores_count': stores_count,
            'pickup_points_count': pickup_points_count,
            'carrier_pickup_points_count': CarrierPickupPoint.objects.filter(
                city_id=city_id,
                is_active=True,
                is_handout=True,
                location__isnull=False,
            ).count()
            if city_id is not None
            else None,
        }

    @route.get(
        path='/checkout/preview',
        summary='Предрасчёт оформления заказа',
        response=CheckoutPreviewSchema,
    )
    def checkout_preview(
        self,
        request,
        stock_item_ids: str | None = None,
        delivery_method: str | None = None,
        city_id: int | None = None,
        store_id: int | None = None,
        network_pickup_point_id: int | None = None,
        transport_company_code: str | None = None,
        carrier_pickup_point_id: int | None = None,
    ):
        """Предрасчёт оформления корзины — данные для экрана чекаута до нажатия «Оформить».

        Разбивает корзину на будущие заказы по продавцам (`groups[]`, по одному
        заказу на продавца), считает суммы по текущим ценам и проверяет
        доступность каждой позиции. Работает и для гостевой корзины,
        но сам checkout требует авторизацию.

        - `items[].is_available=false` — позиция не пройдёт оформление
          (товар кончился или доступно меньше, см. available_qty); в subtotal не входит;
        - `warnings[]` — готовые тексты предупреждений, показывайте пользователю;
        - `delivery_price_type` и `delivery_price` описывают выбранный способ;
          тариф перевозчика оплачивается отдельно и не включён в total.
        """

        if delivery_method not in (None, 'pickup_point', 'network_pickup_point', 'transport_company'):
            raise HttpError(400, 'Неизвестный или недоступный способ получения')
        if stock_item_ids is None:
            result = shopping.get_cart(request)
        else:
            try:
                ids = [int(value) for value in stock_item_ids.split(',')]
                if not ids or len(ids) > 100 or any(value < 1 for value in ids):
                    raise ValueError
            except ValueError:
                raise HttpError(400, 'Передайте через запятую до 100 ID выбранных остатков') from None
            owner = shopping.get_shopping_owner(request)
            items = list(shopping._cart_queryset(owner).filter(stock_item_id__in=ids))
            if {item.stock_item_id for item in items} != set(ids):
                raise HttpError(400, 'Некоторые выбранные товары отсутствуют в корзине')
            result = shopping._cart_payload_from_items(items)
        if delivery_method:
            result['pickup_price'] = 0
            result['delivery_price_type'] = 'carrier_tariff' if delivery_method == 'transport_company' else 'fixed'
            result['delivery_price'] = None if delivery_method == 'transport_company' else 0
        if transport_company_code not in (None, 'cdek', 'dellin'):
            raise HttpError(400, 'Выберите СДЭК или Деловые Линии')
        sellers = Seller.objects.in_bulk(group['seller_id'] for group in result['groups'])
        for group in result['groups']:
            prices = seller_service_prices(sellers[group['seller_id']], delivery_method, transport_company_code)
            group.update(prices)
            group['total'] += sum(prices.values())
        for key in ('packaging_price', 'terminal_delivery_price'):
            result[key] = sum(group[key] for group in result['groups'])
        result['total'] = sum(group['total'] for group in result['groups'])
        selected = (
            (delivery_method == 'pickup_point' and store_id)
            or (delivery_method == 'network_pickup_point' and network_pickup_point_id)
            or (delivery_method == 'transport_company' and carrier_pickup_point_id and transport_company_code)
        )
        result['destination_validated'] = False
        if city_id and selected and result['can_checkout']:
            city = _get_or_404(City, city_id, 'Город не найден')
            if delivery_method == 'transport_company':
                _checkout_carrier_point(
                    CheckoutInput(
                        city_id=city_id,
                        delivery_method=delivery_method,
                        transport_company_code=transport_company_code,
                        carrier_pickup_point_id=carrier_pickup_point_id,
                    ),
                    city,
                )
                if store_id or network_pickup_point_id:
                    raise HttpError(400, 'Для перевозчика выберите только пункт получения перевозчика')
            else:
                if carrier_pickup_point_id or transport_company_code:
                    raise HttpError(400, 'Перевозчик не соответствует способу получения')
                store = _get_or_404(Store, store_id, 'Магазин не найден') if store_id else None
                point = (
                    _get_or_404(PickupPoint, network_pickup_point_id, 'ПВЗ не найден')
                    if network_pickup_point_id
                    else None
                )
                if (delivery_method == 'pickup_point' and point) or (
                    delivery_method == 'network_pickup_point' and store
                ):
                    raise HttpError(400, 'Выберите ровно одну точку получения')
                try:
                    validate_pickup_destination(
                        [item['stock_item'] for item in result['items']],
                        city=city,
                        delivery_method=delivery_method,
                        store=store,
                        network_pickup_point=point,
                    )
                except ValidationError as error:
                    raise HttpError(400, _validation_error_message(error)) from error
            if delivery_method != 'transport_company':
                fee = pickup_price(delivery_method, store=store, point=point)
                result['pickup_price'] = fee * len(result['groups'])
                for group in result['groups']:
                    group['pickup_price'] = fee
                    group['total'] += fee
                result['total'] += result['pickup_price']
            result['destination_validated'] = True
        result['can_checkout'] = result['can_checkout'] and result['destination_validated']
        if not result['destination_validated']:
            result['warnings'].append('Выберите город, способ и пункт получения для проверки оформления')
        return result

    @route.post('/checkout/delivery-estimate', response=dict)
    def delivery_estimate(self, request, data: DeliveryEstimateInput):
        """Возвращает сроки выбранных предложений без оформления заказа и резервов"""
        from order.delivery import estimate_delivery

        _validate_checkout_fields(data)

        if data.delivery_method not in DeliveryTypeChoices.values:
            raise HttpError(422, 'Неизвестный способ получения')
        if data.delivery_method == DeliveryTypeChoices.CITY_COURIER or data.delivery_address:
            raise HttpError(400, 'Курьерская доставка пока недоступна')

        city = _get_or_404(City, data.city_id, 'Город не найден')
        if data.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY:
            _checkout_carrier_point(data, city)
        store = _get_or_404(Store, data.store_id, 'Магазин не найден') if data.store_id else None
        point = (
            _get_or_404(PickupPoint, data.network_pickup_point_id, 'ПВЗ не найден')
            if data.network_pickup_point_id
            else None
        )
        if data.items:
            from catalog.models import ProductStock

            stocks = list(
                ProductStock.objects.available()
                .filter(
                    pk__in=[item.stock_item_id for item in data.items],
                )
                .select_related('warehouse__seller_branch__city__region')
            )
            quantities = {}
            for item in data.items:
                quantities[item.stock_item_id] = quantities.get(item.stock_item_id, 0) + item.quantity
            if len(stocks) != len(quantities) or any(stock.available_qty < quantities[stock.pk] for stock in stocks):
                raise HttpError(400, 'Выбранные предложения недоступны в нужном количестве')
        else:
            cart_items = shopping.get_cart(request)['items']
            if data.stock_item_ids is not None:
                selected = set(data.stock_item_ids)
                cart_items = [item for item in cart_items if item['stock_item_id'] in selected]
                if {item['stock_item_id'] for item in cart_items} != selected:
                    raise HttpError(400, 'Некоторые выбранные товары отсутствуют в корзине')
            if any(not item['is_available'] for item in cart_items):
                raise HttpError(400, 'Выбранные предложения недоступны в нужном количестве')
            stocks = [item['stock_item'] for item in cart_items]
        if not stocks:
            raise HttpError(400, 'Нет выбранных предложений')
        if data.delivery_method == DeliveryTypeChoices.PICKUP_POINT:
            if not store:
                raise HttpError(400, 'Для самовывоза нужно выбрать магазин')
            if {stock.product.seller_id for stock in stocks} != {store.seller_branch.seller_id}:
                raise HttpError(400, 'Самовывоз доступен только для товаров продавца выбранного магазина')
        if data.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT and not point:
            raise HttpError(400, 'Нужно выбрать сетевой ПВЗ')
        if store and (
            data.delivery_method != DeliveryTypeChoices.PICKUP_POINT or store.seller_branch.city_id != city.pk
        ):
            raise HttpError(400, 'Магазин не соответствует способу получения или городу')
        if data.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT and point and point.city_id != city.pk:
            raise HttpError(400, 'ПВЗ не соответствует городу получения')
        try:
            validate_pickup_destination(
                stocks, city=city, delivery_method=data.delivery_method, store=store, network_pickup_point=point
            )
        except ValidationError as error:
            raise HttpError(400, _validation_error_message(error)) from error
        return estimate_delivery(
            stocks,
            city=city,
            delivery_method=data.delivery_method,
            store=store,
            network_pickup_point=point,
            carrier_code=data.transport_company_code,
        )

    @route.post(
        path='/checkout',
        summary='Оформить заказ из корзины',
        response=CheckoutResultSchema,
        auth=django_auth,
    )
    def checkout(self, request, data: CheckoutInput):
        """Оформление заказа: создаёт заказы из корзины (по одному на продавца) с резервированием остатков.

        Требует авторизацию (сессия + CSRF). Обязательные поля: `city_id`,
        `delivery_method`; остальные зависят от способа доставки —
        см. `GET orders/delivery-options`. Перед вызовом показывайте
        `GET orders/checkout/preview`.

        Цены и суммы фиксируются на момент оформления (snapshot), корзина
        очищается. Ответ: `{orders: [{id, number, status, subtotal_snapshot,
        total_snapshot}]}` — дальше ведите пользователя на оплату
        (`POST payments/orders/{id}/create`) или на страницу заказа.

        Ошибки 400: пустая корзина, неизвестный способ доставки, самовывоз при
        товарах нескольких продавцов, нехватка остатков, несоответствие города
        и точки выдачи. 409 — корзина занята параллельной операцией, повторите запрос.
        """

        _validate_checkout_fields(data)
        if data.delivery_method not in DeliveryTypeChoices.values:
            raise HttpError(status_code=400, message='Неизвестный способ доставки')

        if data.delivery_method == DeliveryTypeChoices.CITY_COURIER or data.delivery_address:
            raise HttpError(status_code=400, message='Курьерская доставка пока недоступна')
        if data.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY and (
            data.transport_company_code not in ('cdek', 'dellin') or not data.carrier_pickup_point_id
        ):
            raise HttpError(status_code=400, message='Выберите пункт СДЭК или Деловых Линий')

        owner = shopping.get_shopping_owner(request)
        if owner.is_empty:
            raise HttpError(status_code=400, message='Корзина пуста')

        city = _get_or_404(City, data.city_id, 'Город не найден')

        store = None
        if data.delivery_method == DeliveryTypeChoices.TRANSPORT_COMPANY:
            _checkout_carrier_point(data, city)
        network_pickup_point = None
        if data.delivery_method == DeliveryTypeChoices.PICKUP_POINT:
            if not data.store_id:
                raise HttpError(status_code=400, message='Для самовывоза нужно выбрать магазин')
            store = _get_or_404(Store, data.store_id, 'Магазин не найден')
        elif data.delivery_method == DeliveryTypeChoices.NETWORK_PICKUP_POINT:
            if not data.network_pickup_point_id:
                raise HttpError(status_code=400, message='Нужно выбрать сетевой ПВЗ')
            network_pickup_point = _get_or_404(PickupPoint, data.network_pickup_point_id, 'Сетевой ПВЗ не найден')
        elif data.delivery_method in CARRIER_DELIVERY_METHODS and data.network_pickup_point_id:
            network_pickup_point = _get_or_404(PickupPoint, data.network_pickup_point_id, 'ПВЗ отгрузки не найден')

        try:
            with redis_lock(owner.lock_key, timeout=30, blocking=True, blocking_timeout=5):
                orders = self._checkout(
                    request=request,
                    owner=owner,
                    data=data,
                    city=city,
                    store=store,
                    network_pickup_point=network_pickup_point,
                )
        except LockNotAcquiredError as exc:
            raise HttpError(status_code=409, message='Не удалось заблокировать корзину') from exc

        return {'orders': orders}

    @transaction.atomic
    def _checkout(
        self,
        *,
        request,
        owner,
        data: CheckoutInput,
        city,
        store,
        network_pickup_point,
    ) -> list[Order]:
        queryset = CartItem.objects.select_for_update().filter(**owner.filters)
        if data.stock_item_ids is not None:
            queryset = queryset.filter(stock_item_id__in=data.stock_item_ids)
        cart_items = list(queryset.select_related('stock_item', 'stock_item__product').order_by('id'))
        if data.stock_item_ids is not None and {item.stock_item_id for item in cart_items} != set(data.stock_item_ids):
            raise HttpError(status_code=400, message='Некоторые выбранные товары отсутствуют в корзине')
        if not cart_items:
            raise HttpError(status_code=400, message='Корзина пуста')

        items_by_seller: dict[int, list[CartItem]] = {}
        for cart_item in cart_items:
            seller_id = cart_item.stock_item.product.seller_id
            items_by_seller.setdefault(seller_id, []).append(cart_item)

        if data.delivery_method == DeliveryTypeChoices.PICKUP_POINT and len(items_by_seller) > 1:
            raise HttpError(
                status_code=400,
                message='Самовывоз доступен только для товаров одного продавца. Оформите заказы по отдельности.',
            )

        orders: list[Order] = []
        # Все корзины блокируют продавцов в одном порядке, независимо от того,
        # в какой последовательности покупатель добавил товары.
        for seller_id in sorted(items_by_seller):
            seller_items = items_by_seller[seller_id]
            lines = [
                services.OrderLine(stock_item_id=cart_item.stock_item_id, quantity=cart_item.quantity)
                for cart_item in seller_items
            ]
            try:
                order = services.place_order(
                    customer=request.user,
                    city=city,
                    delivery_method=data.delivery_method,
                    lines=lines,
                    store=store,
                    network_pickup_point=network_pickup_point,
                    transport_company_code=data.transport_company_code,
                    delivery_address=data.delivery_address,
                    comment=data.comment,
                    carrier_pickup_point=(
                        _get_or_404(CarrierPickupPoint, data.carrier_pickup_point_id, 'ПВЗ перевозчика не найден')
                        if data.carrier_pickup_point_id
                        else None
                    ),
                    recipient_name=data.recipient_name,
                    recipient_phone=data.recipient_phone,
                    requires_online_payment=data.requires_online_payment,
                    expected_prices=data.expected_prices,
                )
            except ValidationError as error:
                raise HttpError(status_code=400, message=_validation_error_message(error)) from error

            orders.append(order)

        if data.expected_total is not None and sum(order.total_snapshot for order in orders) != data.expected_total:
            raise HttpError(400, 'Итоговая сумма изменилась. Обновите расчёт и подтвердите стоимость')
        CartItem.objects.filter(pk__in=[cart_item.pk for cart_item in cart_items]).delete()

        logger.info(
            'Checkout completed: %s order(s) for user %s',
            len(orders),
            request.user.pk,
            extra={'order_numbers': [order.number for order in orders]},
        )

        return orders

    @route.get(
        path='',
        summary='Мои заказы',
        response=OrderListPageSchema,
        auth=django_auth,
    )
    def list_orders(self, request, cursor: str | None = None, page_size: int | None = None):
        """Заказы текущего пользователя, новые сверху.

        Курсорная пагинация: `{results[], next, previous}` — курсоры передавайте
        в `cursor` как есть. В каждом заказе: number, status, delivery_method,
        total_snapshot, items_count и `payment_status` — статус последнего платежа
        (`unpaid`, если платежей не было).
        """
        queryset = (
            Order.objects.filter(customer=request.user)
            .select_related('city', 'store', 'network_pickup_point', 'carrier_pickup_point')
            .prefetch_related(
                Prefetch(
                    'items',
                    queryset=OrderItem.objects.select_related('product', 'product__brand')
                    .prefetch_related(
                        Prefetch(
                            'product__pictures',
                            queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                            to_attr='prefetched_pictures',
                        )
                    )
                    .order_by('id'),
                ),
                Prefetch('payments', queryset=OrderPayment.objects.order_by('-created_at')),
            )
            .annotate(items_count=Count('items', distinct=True))
        )
        return _ORDERS_PAGINATOR.paginate_queryset(
            queryset,
            _ORDERS_PAGINATOR.Input(cursor=cursor, page_size=page_size),
            request,
        )

    @staticmethod
    def _order_detail_queryset(user):
        return (
            Order.objects.filter(customer=user)
            .select_related('city', 'store', 'network_pickup_point', 'carrier_pickup_point')
            .prefetch_related(
                Prefetch(
                    'items',
                    queryset=OrderItem.objects.select_related('product', 'product__brand')
                    .prefetch_related(
                        Prefetch(
                            'product__pictures',
                            queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                            to_attr='prefetched_pictures',
                        )
                    )
                    .order_by('id'),
                ),
                Prefetch('payments', queryset=OrderPayment.objects.order_by('-created_at')),
            )
        )

    @route.get(
        path='/{int:order_id}',
        summary='Детали заказа',
        response=OrderDetailSchema,
        auth=django_auth,
    )
    def get_order(self, request, order_id: int):
        """Детали заказа текущего пользователя.

        Позиции с ценами на момент оформления, точка выдачи/адрес доставки,
        трек-номер и последний платёж. Сумма скидок позиций вычитается из
        subtotal_snapshot при расчёте total_snapshot.

        `payment.confirmation_url` — действующая ссылка на оплату ЮKassa, если платёж
        создан и не оплачен; статус оплаты обновляется webhook'ом — опрашивайте этот
        эндпоинт после возврата с оплаты. 404 — чужой или несуществующий заказ.
        """
        order = self._order_detail_queryset(request.user).filter(pk=order_id).first()
        if order is None:
            raise HttpError(status_code=404, message='Заказ не найден')
        return order

    @route.post(
        path='/{int:order_id}/cancel',
        summary='Отменить заказ',
        response=OrderDetailSchema,
        auth=django_auth,
    )
    def cancel_order(self, request, order_id: int, data: OrderCancelInput | None = None):
        """Отмена заказа покупателем.

        Доступна только в статусах `new` и `confirmed` — дальше заказ уже в работе,
        отмена через поддержку (в этом случае 400 с текстом для пользователя).

        Освобождает резервы; если заказ был оплачен онлайн — автоматически
        создаётся возврат на карту. Тело запроса опционально: `{reason: string}`.
        Ответ — обновлённые детали заказа (`status=canceled`, `canceled_at`).
        """

        order = Order.objects.filter(pk=order_id, customer=request.user).first()
        if order is None:
            raise HttpError(status_code=404, message='Заказ не найден')

        if order.status not in CUSTOMER_CANCELABLE_STATUSES:
            raise HttpError(
                status_code=400,
                message='Заказ уже в работе и не может быть отменён — обратитесь в поддержку',
            )

        reason = (data.reason if data else None) or 'Отменён покупателем'
        try:
            services.cancel_order(order, user=request.user, reason=reason)
        except ValidationError as error:
            raise HttpError(status_code=400, message=_validation_error_message(error)) from error

        return self._order_detail_queryset(request.user).get(pk=order_id)
