from datetime import UTC, time, datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

from core.models import CartItem
from order.models import Order
from seller.models import Seller, StoreWorkingHours, WarehouseWorkingHours
from tests.order.test_app import OrderTestBase
from transport_companies.common.models import CarrierPickupPoint


class CheckoutContractTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.city.timezone = ZoneInfo('Asia/Yekaterinburg')
        self.city.save()
        self.seller, self.warehouse, self.store = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.stock = self.create_stock(self.create_product(self.seller), self.warehouse, qty=10)
        self.point = CarrierPickupPoint.objects.create(
            carrier_code='dellin',
            external_code='contract',
            city=self.city,
            name='Терминал',
            address='Адрес',
            location=self.city.location,
        )
        Seller.objects.filter(pk=self.seller.pk).update(dellin_packaging_price=350, dellin_terminal_delivery_price=500)
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=2)
        self.client.force_login(self.customer)
        self.selection = {
            'city_id': self.city.pk,
            'delivery_method': 'transport_company',
            'transport_company_code': 'dellin',
            'carrier_pickup_point_id': self.point.pk,
        }

    def post(self, path, data):
        return self.client.post(path, data, content_type='application/json', secure=True)

    def test_fees_once_per_order_preview_checkout_and_point_change(self):
        response = self.client.get('/api/orders/checkout/preview', self.selection, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        preview = response.json()
        self.assertEqual(
            (preview['packaging_price'], preview['terminal_delivery_price'], preview['total']), (350, 500, 2850)
        )
        self.assertTrue(preview['can_checkout'])
        self.assertIsNone(preview['delivery_price'])
        response = self.post('/api/orders/checkout', {**self.selection, 'expected_total': 2850})
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get(customer=self.customer)
        self.assertEqual(
            (order.assembly_price_snapshot, order.delivery_price_snapshot, order.total_snapshot), (350, 500, 2850)
        )
        self.assertEqual(sum(item['amount'] for item in order.service_fee_items), 850)
        Seller.objects.filter(pk=self.seller.pk).update(dellin_packaging_price=999)
        response = self.post(
            '/api/orders/pickup-point', {'order_ids': [order.pk], 'carrier_pickup_point_id': self.point.pk}
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual((order.assembly_price_snapshot, order.total_snapshot), (350, 2850))

    def test_changed_service_price_rolls_back_checkout(self):
        response = self.post('/api/orders/checkout', {**self.selection, 'expected_total': 2000})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertEqual(CartItem.objects.get(user=self.customer).quantity, 2)

    def test_services_are_charged_once_for_each_seller(self):
        seller, warehouse, _ = self.create_seller_stack(self.create_user(3), self.city, 2)
        seller.dellin_packaging_price = 50
        seller.dellin_terminal_delivery_price = 100
        seller.save()
        stock = self.create_stock(self.create_product(seller, 2), warehouse, qty=5)
        CartItem.objects.create(user=self.customer, stock_item=stock, quantity=3)
        preview = self.client.get('/api/orders/checkout/preview', self.selection, secure=True).json()
        self.assertEqual(preview['total'], 6000)
        self.assertEqual((preview['packaging_price'], preview['terminal_delivery_price']), (400, 600))
        response = self.post('/api/orders/checkout', {**self.selection, 'expected_total': 6000})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(order['total_snapshot'] for order in response.json()['orders']), [2850, 3150])

    def test_mixed_local_and_remote_items_can_choose_carrier(self):
        remote_city = self.create_city(2)
        _, warehouse, _ = self.create_seller_stack(self.create_user(3), remote_city, 2)
        branch = warehouse.seller_branch
        branch.seller = self.seller
        branch.save()
        stock = self.create_stock(self.stock.product, warehouse)
        response = self.post(
            '/api/orders/receiving-options',
            {
                'city_id': self.city.pk,
                'items': [{'stock_item_id': self.stock.pk, 'quantity': 1}, {'stock_item_id': stock.pk, 'quantity': 1}],
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([method['code'] for method in response.json()['methods']], ['dellin'])

    def test_map_explains_unmapped_point_and_settings_require_csrf(self):
        from django.test import Client

        self.point.city = None
        self.point.save()
        response = self.client.get('/api/transport/pickup-points', {'carrier_code': 'dellin'}, secure=True)
        self.assertFalse(response.json()[0]['selectable'])
        self.assertTrue(response.json()[0]['unavailable_reason'])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.seller.owner)
        response = client.put(
            f'/api/seller/sellers/{self.seller.pk}/delivery-prices',
            {
                'cdek_packaging_price': 0,
                'cdek_terminal_delivery_price': 0,
                'dellin_packaging_price': 0,
                'dellin_terminal_delivery_price': 0,
            },
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 403)

    def test_pickup_free_and_preview_requires_valid_destination(self):
        response = self.client.get('/api/orders/checkout/preview', {'delivery_method': 'pickup_point'}, secure=True)
        self.assertFalse(response.json()['can_checkout'])
        self.assertFalse(response.json()['destination_validated'])
        data = {'city_id': self.city.pk, 'delivery_method': 'pickup_point', 'store_id': self.store.pk}
        response = self.client.get('/api/orders/checkout/preview', data, secure=True)
        self.assertTrue(response.json()['can_checkout'])
        self.assertEqual(response.json()['total'], 2000)
        self.assertEqual(response.json()['pickup_price'], 0)
        response = self.post('/api/orders/checkout', data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['orders'][0]['total_snapshot'], 2000)

    def test_settings_permissions_validation_and_carrier_separation(self):
        path = f'/api/seller/sellers/{self.seller.pk}/delivery-prices'
        values = {
            'cdek_packaging_price': 10,
            'cdek_terminal_delivery_price': 20,
            'dellin_packaging_price': 350,
            'dellin_terminal_delivery_price': 500,
        }
        self.assertEqual(self.client.put(path, values, content_type='application/json', secure=True).status_code, 403)
        self.client.force_login(self.seller.owner)
        response = self.client.put(path, values, content_type='application/json', secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), values)
        self.assertEqual(
            self.client.put(
                path, {**values, 'cdek_packaging_price': -1}, content_type='application/json', secure=True
            ).status_code,
            422,
        )

    def test_tiles_and_cart_share_calendar_estimate_after_quantity_update(self):
        self.warehouse.preparation_minutes = 30
        self.warehouse.save()
        for weekday in range(1, 8):
            WarehouseWorkingHours.objects.create(
                warehouse=self.warehouse, weekday=weekday, opens_at=time(9), closes_at=time(18)
            )
            StoreWorkingHours.objects.create(store=self.store, weekday=weekday, opens_at=time(9), closes_at=time(18))
        for now, expected in (
            (datetime(2026, 11, 2, 12, tzinfo=UTC), '2026-11-02T17:30:00+05:00'),
            (datetime(2026, 11, 2, 12, 50, tzinfo=UTC), '2026-11-03T09:20:00+05:00'),
        ):
            with self.subTest(now=now), patch('order.delivery.timezone.now', return_value=now):
                response = self.post(
                    '/api/orders/receiving-options',
                    {
                        'city_id': self.city.pk,
                        'items': [{'stock_item_id': self.stock.pk, 'quantity': 2}],
                    },
                )
                self.assertEqual(response.status_code, 200, response.content)
                method = response.json()['methods'][0]
                self.assertEqual(method['ready_at'], expected)
                response = self.client.patch(
                    f'/api/user/cart/items/{self.stock.pk}?city_id={self.city.pk}',
                    {'quantity': 3},
                    content_type='application/json',
                    secure=True,
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['items'][0]['receiving_details'][0]['ready_at'], expected)
