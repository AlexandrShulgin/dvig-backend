from core.models import CartItem
from order.models import Order
from pickup.models import PickupPoint
from payment.services import build_order_service_receipt_items
from tests.order.test_app import OrderTestBase


class PickupPriceTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.seller, self.warehouse, self.store = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.stock = self.create_stock(self.create_product(self.seller), self.warehouse, qty=10)
        self.point = self.create_pickup_point(self.create_user(3), self.city)
        self.connect_pickup_point(self.warehouse, self.point)
        self.client.force_login(self.customer)
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=2)

    def test_store_and_network_price_preview_order_and_receipt(self):
        for method, point, fields in (
            ('pickup_point', self.store, {'store_id': self.store.pk}),
            ('network_pickup_point', self.point, {'network_pickup_point_id': self.point.pk}),
        ):
            with self.subTest(method=method):
                point.pickup_price = 100
                point.save()
                selection = {'city_id': self.city.pk, 'delivery_method': method, **fields}
                preview = self.client.get('/api/orders/checkout/preview', selection, secure=True).json()
                self.assertEqual((preview['pickup_price'], preview['total']), (100, 2100))
                self.assertEqual(preview['groups'][0]['pickup_price'], 100)
                response = self.client.post(
                    '/api/orders/checkout',
                    {**selection, 'expected_total': 2100},
                    content_type='application/json',
                    secure=True,
                )
                self.assertEqual(response.status_code, 200, response.content)
                order = Order.objects.get(pk=response.json()['orders'][0]['id'])
                self.assertEqual(
                    (order.pickup_price_snapshot, order.assembly_price_snapshot, order.delivery_price_snapshot),
                    (100, 0, 0),
                )
                receipt = build_order_service_receipt_items(order)
                self.assertEqual(receipt[0]['amount']['value'], '100.00')
                point.pickup_price = 500
                point.save()
                order.refresh_from_db()
                self.assertEqual(order.total_snapshot, 2100)
                CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=2)

    def test_price_change_rolls_back_and_options_show_point_price(self):
        self.point.pickup_price = 100
        self.point.save()
        response = self.client.post(
            '/api/orders/receiving-options',
            {
                'city_id': self.city.pk,
                'items': [{'stock_item_id': self.stock.pk, 'quantity': 1}],
            },
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.json()['network_pickup_points'][0]['pickup_price'], 100)
        response = self.client.post(
            '/api/orders/checkout',
            {
                'city_id': self.city.pk,
                'delivery_method': 'network_pickup_point',
                'network_pickup_point_id': self.point.pk,
                'expected_total': 2000,
            },
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)

    def test_changing_point_recalculates_fee_but_same_point_preserves_snapshot(self):
        response = self.client.post(
            '/api/orders/checkout',
            {
                'city_id': self.city.pk,
                'delivery_method': 'network_pickup_point',
                'network_pickup_point_id': self.point.pk,
            },
            content_type='application/json',
            secure=True,
        )
        order_id = response.json()['orders'][0]['id']
        target = self.create_pickup_point(self.point.owner, self.city, 2)
        target.pickup_price = 100
        target.save()
        self.connect_pickup_point(self.warehouse, target)
        for price in (100, 500):
            PickupPoint.objects.filter(pk=target.pk).update(pickup_price=price)
            response = self.client.post(
                '/api/orders/pickup-point',
                {
                    'order_ids': [order_id],
                    'network_pickup_point_id': target.pk,
                },
                content_type='application/json',
                secure=True,
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['orders'][0]['pickup_price_snapshot'], 100)
            self.assertEqual(response.json()['orders'][0]['total_snapshot'], 2100)
