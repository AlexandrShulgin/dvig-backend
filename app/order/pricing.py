"""Фиксированные услуги продавца; внешний тариф не входит в оплату на сайте"""


def seller_service_prices(seller, delivery_method, carrier_code):
    if delivery_method != 'transport_company' or carrier_code not in ('cdek', 'dellin'):
        return {'packaging_price': 0, 'terminal_delivery_price': 0}
    return {
        'packaging_price': getattr(seller, f'{carrier_code}_packaging_price'),
        'terminal_delivery_price': getattr(seller, f'{carrier_code}_terminal_delivery_price'),
    }


def apply_seller_service_prices(order):
    prices = seller_service_prices(order.seller, order.delivery_method, order.transport_company_code)
    order.assembly_price_snapshot = prices['packaging_price']
    order.delivery_price_snapshot = prices['terminal_delivery_price']
    order.pickup_price_snapshot = pickup_price(
        order.delivery_method, store=order.store, point=order.network_pickup_point
    )


def pickup_price(delivery_method, *, store=None, point=None):
    if delivery_method == 'pickup_point' and store:
        return store.pickup_price
    if delivery_method == 'network_pickup_point' and point:
        return point.pickup_price
    return 0
