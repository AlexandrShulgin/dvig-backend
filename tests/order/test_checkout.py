from types import SimpleNamespace

from core.models import CartItem
from order.models import Order, DeliveryTypeChoices
from order.schemas import CheckoutInput
from order.controllers import OrderController
from tests.order.test_app import OrderTestBase

from ninja.errors import HttpError


class MultiSellerCheckoutTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.seller, warehouse, _ = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.second_seller, second_warehouse, _ = self.create_seller_stack(self.create_user(3), self.city, 2)
        self.stock = self.create_stock(self.create_product(self.seller, 1), warehouse, qty=3)
        self.second_stock = self.create_stock(self.create_product(self.second_seller, 2), second_warehouse, qty=3)
        self.point = self.create_pickup_point(self.create_user(4), self.city)
        self.connect_pickup_point(warehouse, self.point)
        self.connect_pickup_point(second_warehouse, self.point)
        # Порядок корзины намеренно противоположен порядку продавцов.
        CartItem.objects.create(user=self.customer, stock_item=self.second_stock, quantity=1)
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=1)

    def checkout(self):
        return OrderController()._checkout(
            request=SimpleNamespace(user=self.customer),
            owner=SimpleNamespace(filters={'user': self.customer}),
            data=CheckoutInput(city_id=self.city.pk, delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT),
            city=self.city,
            store=None,
            network_pickup_point=self.point,
        )

    def test_sellers_are_processed_in_stable_order(self):
        orders = self.checkout()
        self.assertEqual([order.seller_id for order in orders], sorted([self.seller.pk, self.second_seller.pk]))
        self.stock.refresh_from_db()
        self.second_stock.refresh_from_db()
        self.assertEqual((self.stock.reserved_qty, self.second_stock.reserved_qty), (1, 1))
        self.assertFalse(CartItem.objects.filter(user=self.customer).exists())

    def test_second_seller_failure_rolls_back_all_orders_reserves_and_cart_changes(self):
        self.second_stock.qty = 0
        self.second_stock.save(update_fields=['qty'])
        with self.assertRaises(HttpError):
            self.checkout()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())
        self.assertEqual(CartItem.objects.filter(user=self.customer).count(), 2)

    def test_checkout_only_selected_items_preserves_the_rest(self):
        orders = OrderController()._checkout(
            request=SimpleNamespace(user=self.customer),
            owner=SimpleNamespace(filters={'user': self.customer}),
            data=CheckoutInput(
                city_id=self.city.pk, delivery_method='network_pickup_point', stock_item_ids=[self.stock.pk]
            ),
            city=self.city,
            store=None,
            network_pickup_point=self.point,
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(list(CartItem.objects.values_list('stock_item_id', flat=True)), [self.second_stock.pk])

    def test_preview_prices_selected_method_and_only_selected_items(self):
        self.client.force_login(self.customer)
        for method, price_type, price in (
            ('pickup_point', 'fixed', 0),
            ('network_pickup_point', 'fixed', 0),
            ('transport_company', 'carrier_tariff', None),
        ):
            response = self.client.get(
                '/api/orders/checkout/preview',
                {'stock_item_ids': str(self.stock.pk), 'delivery_method': method},
                secure=True,
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data['pickup_price'], 0)
            self.assertEqual((data['delivery_price_type'], data['delivery_price']), (price_type, price))
            self.assertEqual([group['seller_id'] for group in data['groups']], [self.seller.pk])

    def test_selected_item_not_in_cart_is_rejected(self):
        with self.assertRaises(HttpError):
            OrderController()._checkout(
                request=SimpleNamespace(user=self.customer),
                owner=SimpleNamespace(filters={'user': self.customer}),
                data=CheckoutInput(
                    city_id=self.city.pk, delivery_method='network_pickup_point', stock_item_ids=[999999]
                ),
                city=self.city,
                store=None,
                network_pickup_point=self.point,
            )
