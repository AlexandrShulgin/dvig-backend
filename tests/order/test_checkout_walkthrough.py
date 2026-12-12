"""HTTP-прогон для ревью; API_TRACE в stdout содержит только вымышленные данные"""

import json

from datetime import UTC, time, datetime
from unittest.mock import patch

from django.contrib.gis.geos import Point

from seller.models import StoreWorkingHours, WarehouseWorkingHours
from tests.order.test_app import OrderTestBase
from transport_companies.common.models import CarrierPickupPoint


class CheckoutWalkthroughTests(OrderTestBase):
    def call_api(self, label, method, path, data=None, expected=200):
        if method == 'get':
            response = self.client.get(path, data or {}, secure=True)
        else:
            response = getattr(self.client, method)(
                path, data=json.dumps(data or {}), content_type='application/json', secure=True
            )
        payload = response.json()
        print(  # noqa: T201 — журнал HTTP для ручного ревью
            'API_TRACE '
            + json.dumps(
                {
                    'step': label,
                    'method': method.upper(),
                    'path': path,
                    'request': data,
                    'status': response.status_code,
                    'response': payload,
                },
                ensure_ascii=False,
            )
        )
        self.assertEqual(response.status_code, expected, payload)
        return payload

    def test_http_walkthrough(self):
        """Проверяет оформление и сохраняет наблюдаемые расхождения без внешних оплат"""
        customer = self.create_user(1)
        city = self.create_city()
        remote = self.create_city(2)
        seller, warehouse, store = self.create_seller_stack(self.create_user(2), city, 1)
        seller.cdek_packaging_price = 350
        seller.cdek_terminal_delivery_price = 500
        seller.save()
        warehouse.preparation_minutes = 30
        warehouse.location = city.location
        warehouse.save()
        store.location = city.location
        store.save()
        for weekday in range(1, 8):
            WarehouseWorkingHours.objects.create(
                warehouse=warehouse, weekday=weekday, opens_at=time(9), closes_at=time(18)
            )
            StoreWorkingHours.objects.create(store=store, weekday=weekday, opens_at=time(9), closes_at=time(18))
        product = self.create_product(seller)
        stock = self.create_stock(product, warehouse, qty=10)
        point = self.create_pickup_point(self.create_user(3), city)
        self.connect_pickup_point(warehouse, point)
        self.client.force_login(customer)
        item = {'stock_item_id': stock.pk, 'quantity': 1}
        local = {
            'city_id': city.pk,
            'delivery_method': 'pickup_point',
            'store_id': store.pk,
            'stock_item_ids': [stock.pk],
        }
        self.call_api('01_card', 'get', f'/api/catalog/products/{product.pk}', {'city_id': city.pk})
        self.call_api('02_add_cart', 'post', '/api/user/cart/items', item)
        self.call_api('03_cart_city', 'get', '/api/user/cart', {'city_id': city.pk})
        self.call_api('04_local_tiles', 'post', '/api/orders/receiving-options', {'city_id': city.pk, 'items': [item]})
        self.call_api(
            '05_preview',
            'get',
            '/api/orders/checkout/preview',
            {
                'stock_item_ids': str(stock.pk),
                'delivery_method': 'pickup_point',
                'city_id': city.pk,
                'store_id': store.pk,
            },
        )
        with patch('order.delivery.timezone.now', return_value=datetime(2026, 11, 2, 12, tzinfo=UTC)):
            self.call_api('06_local_estimate', 'post', '/api/orders/checkout/delivery-estimate', local)
        result = self.call_api('07_local_checkout', 'post', '/api/orders/checkout', local)
        self.call_api('08_order', 'get', '/api/orders/' + str(result['orders'][0]['id']))
        self.call_api('09_cart_after_checkout', 'get', '/api/user/cart')
        self.call_api('10_add_for_network', 'post', '/api/user/cart/items', item)
        network = {
            'city_id': city.pk,
            'delivery_method': 'network_pickup_point',
            'network_pickup_point_id': point.pk,
            'stock_item_ids': [stock.pk],
        }
        self.call_api('11_network_checkout', 'post', '/api/orders/checkout', network)
        carrier_points = []
        for code in ('cdek', 'dellin'):
            carrier_points.append(  # noqa: PERF401 — создание тестовых записей
                CarrierPickupPoint.objects.create(
                    carrier_code=code,
                    external_code='audit-' + code,
                    city=remote,
                    name='Тестовый ' + code,
                    address='Вымышленный адрес',
                    location=remote.location,
                )
            )
        closed = CarrierPickupPoint.objects.create(
            carrier_code='dellin',
            external_code='audit-closed',
            city=remote,
            name='Закрытая тестовая точка',
            address='Вымышленный закрытый адрес',
            location=remote.location,
            is_active=False,
        )
        unmapped = CarrierPickupPoint.objects.create(
            carrier_code='dellin',
            external_code='audit-no-city',
            city=None,
            name='Тестовая точка без города',
            address='Вымышленный адрес без города',
            location=Point(remote.location.x + 0.01, remote.location.y, srid=4326),
        )
        self.call_api(
            '12_remote_tiles', 'post', '/api/orders/receiving-options', {'city_id': remote.pk, 'items': [item]}
        )
        self.call_api(
            '13_map',
            'get',
            '/api/transport/pickup-points',
            {'latitude': remote.location.y, 'longitude': remote.location.x},
        )
        self.call_api('14_add_for_carrier', 'post', '/api/user/cart/items', item)
        invalid = {
            'city_id': remote.pk,
            'delivery_method': 'transport_company',
            'transport_company_code': 'cdek',
            'carrier_pickup_point_id': 999999,
            'stock_item_ids': [stock.pk],
        }
        self.call_api(
            '15_invalid_point_estimate', 'post', '/api/orders/checkout/delivery-estimate', invalid, expected=404
        )
        self.call_api('16_invalid_point_checkout', 'post', '/api/orders/checkout', invalid, expected=404)
        carrier = {**invalid, 'carrier_pickup_point_id': carrier_points[0].pk}
        self.call_api(
            '17_carrier_preview',
            'get',
            '/api/orders/checkout/preview',
            {**carrier, 'stock_item_ids': str(stock.pk)},
        )
        result = self.call_api('18_carrier_checkout', 'post', '/api/orders/checkout', carrier)
        self.call_api(
            '19_same_carrier_point_change',
            'post',
            '/api/orders/pickup-point',
            {'order_ids': [result['orders'][0]['id']], 'carrier_pickup_point_id': carrier_points[0].pk},
            expected=200,
        )
        self.call_api(
            '20_courier_rejected',
            'post',
            '/api/orders/checkout',
            {'city_id': city.pk, 'delivery_method': 'city_courier'},
            expected=400,
        )
        self.call_api('21_add_for_negative_cases', 'post', '/api/user/cart/items', item)
        for label, destination, status in [('22_closed_point', closed, 404), ('23_unmapped_point', unmapped, 400)]:
            self.call_api(
                label,
                'post',
                '/api/orders/checkout',
                {
                    **carrier,
                    'transport_company_code': 'dellin',
                    'carrier_pickup_point_id': destination.pk,
                },
                expected=status,
            )
        store.is_active = False
        store.save()
        point.is_active = False
        point.save()
        card = self.call_api(
            '24_carrier_only_card', 'get', f'/api/catalog/products/{product.pk}', {'city_id': remote.pk}
        )
        self.assertTrue(card['in_stock'])
        self.assertEqual(card['selected_offer']['stock_item_id'], stock.pk)
        self.assertEqual(card['selected_offer']['receiving_methods'], ['cdek', 'dellin'])
        self.call_api(
            '25_carrier_only_tiles', 'post', '/api/orders/receiving-options', {'city_id': remote.pk, 'items': [item]}
        )
