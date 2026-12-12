import json

from django.core.exceptions import ValidationError

from core.models import CartItem
from order.models import Order
from seller.models import WarehouseStoreRoute
from catalog.models import ProductStock
from order.services import OrderLine, place_order
from tests.order.test_app import OrderTestBase
from transport_companies.common.models import CarrierPickupPoint


class ReceivingOptionsTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city(1)
        self.seller, self.warehouse, self.store = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.product = self.create_product(self.seller)
        self.stock = self.create_stock(self.product, self.warehouse, qty=5)

    def options(self, items=None, city_id=None):
        return self.client.post(
            '/api/orders/receiving-options',
            content_type='application/json',
            data=json.dumps(
                {
                    'city_id': city_id or self.city.pk,
                    'items': items or [{'stock_item_id': self.stock.pk, 'quantity': 1}],
                }
            ),
            secure=True,
        )

    def test_direct_pickup_available_and_courier_hidden(self):
        response = self.options()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        methods = {method['code']: method for method in payload['methods']}
        self.assertEqual(methods['pickup_point']['status'], 'available')
        self.assertEqual(set(methods), {'pickup_point'})
        self.assertEqual(methods['pickup_point']['map_carriers'], ['cdek'])
        self.assertEqual(methods['pickup_point']['price'], 0)
        self.assertEqual(methods['pickup_point']['price_type'], 'fixed')
        self.assertEqual(payload['stores'][0]['id'], self.store.pk)
        self.assertFalse(payload['stores'][0]['requires_transfer'])
        self.assertEqual(payload['stores'][0]['city']['id'], self.city.pk)

    def test_carrier_validation_matches_in_estimate_and_checkout(self):
        self.client.force_login(self.customer)
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=1)
        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek',
            external_code='validation',
            city=self.city,
            name='Пункт',
            address='Адрес',
            location=self.city.location,
        )
        data = {
            'city_id': self.city.pk,
            'delivery_method': 'transport_company',
            'transport_company_code': 'cdek',
            'carrier_pickup_point_id': point.pk,
        }
        for changes in ({'is_handout': False}, {'location': None}, {'city': None}, {'carrier_code': 'dellin'}):
            with self.subTest(changes=changes):
                CarrierPickupPoint.objects.filter(pk=point.pk).update(**changes)
                for path in ('/api/orders/checkout/delivery-estimate', '/api/orders/checkout'):
                    response = self.client.post(path, data, content_type='application/json', secure=True)
                    self.assertEqual(response.status_code, 400, response.content)
                CarrierPickupPoint.objects.filter(pk=point.pk).update(
                    is_handout=True,
                    location=self.city.location,
                    city=self.city,
                    carrier_code='cdek',
                )
        self.assertEqual(CartItem.objects.filter(user=self.customer).count(), 1)
        self.assertFalse(Order.objects.filter(customer=self.customer).exists())

    def test_cart_and_card_use_same_local_methods_as_receiving_options(self):
        self.client.force_login(self.customer)
        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=1)
        cart = self.client.get('/api/user/cart', {'city_id': self.city.pk}, secure=True)
        self.assertEqual(cart.status_code, 200, cart.content)
        methods = [method['code'] for method in self.options().json()['methods']]
        self.assertEqual(cart.json()['items'][0]['receiving_methods'], methods)

    def test_store_of_other_city_can_be_selected_explicitly(self):
        other_city = self.create_city(2)
        _, _, other_store = self.create_seller_stack(self.create_user(3), other_city, 2)
        other_store.seller_branch.seller = self.seller
        other_store.seller_branch.save(update_fields=['seller'])
        WarehouseStoreRoute.objects.create(warehouse=self.warehouse, store=other_store, transit_minutes=120)
        payload = self.options(city_id=other_city.pk).json()
        self.assertEqual([store['id'] for store in payload['stores']], [other_store.pk])
        self.assertTrue(payload['stores'][0]['requires_transfer'])

    def test_remote_carriers_are_separate_tiles_with_map_filters(self):
        city = self.create_city(2)
        for code in ('cdek', 'dellin', 'yandex_go'):
            CarrierPickupPoint.objects.create(
                carrier_code=code, external_code=code, city=city, name=code, address=code, location=city.location
            )
        methods = {method['code']: method for method in self.options(city_id=city.pk).json()['methods']}
        self.assertEqual(set(methods), {'cdek', 'dellin'})
        self.assertEqual(methods['dellin']['map_carriers'], ['cdek', 'dellin'])
        self.assertEqual(methods['cdek']['delivery_time'], 'от 1 дня')
        self.assertIsNone(methods['cdek']['price'])

    def test_point_without_route_not_offered_and_checkout_rejects_it(self):
        point = self.create_pickup_point(self.customer, self.city)
        self.assertEqual(self.options().json()['network_pickup_points'], [])
        with self.assertRaises(ValidationError):
            place_order(
                customer=self.customer,
                city=self.city,
                delivery_method='network_pickup_point',
                lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
                network_pickup_point=point,
            )
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertFalse(Order.objects.exists())

    def test_network_route_is_offered_and_checkout_accepts_it(self):
        point = self.create_pickup_point(self.customer, self.city)
        self.connect_pickup_point(self.warehouse, point)
        payload = self.options().json()
        method = next(method for method in payload['methods'] if method['code'] == 'network_pickup_point')
        self.assertEqual((method['price'], method['price_type']), (0, 'fixed'))
        self.assertEqual([p['id'] for p in payload['network_pickup_points']], [point.pk])
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method='network_pickup_point',
            lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
            network_pickup_point=point,
        )
        self.assertEqual(order.network_pickup_point_id, point.pk)
        self.assertTrue(order.delivery_quote_confirmed)
        self.assertEqual(order.delivery_price_snapshot, 0)

    def test_all_stocks_must_reach_same_point(self):
        _, second_warehouse, _ = self.create_seller_stack(self.create_user(3), self.city, 2)
        second_warehouse.seller_branch.seller = self.seller
        # The fixture needs a separate branch in another city to preserve seller/city uniqueness.
        second_warehouse.seller_branch.city = self.create_city(2)
        second_warehouse.seller_branch.save(update_fields=['seller', 'city'])
        second_stock = self.create_stock(self.product, second_warehouse)
        point = self.create_pickup_point(self.customer, self.city)
        self.connect_pickup_point(self.warehouse, point)
        items = [{'stock_item_id': stock.pk, 'quantity': 1} for stock in [self.stock, second_stock]]
        self.assertEqual(self.options(items=items).json()['network_pickup_points'], [])
        self.connect_pickup_point(second_warehouse, point)
        self.assertEqual(len(self.options(items=items).json()['network_pickup_points']), 1)

    def test_repeated_items_are_aggregated_before_stock_validation(self):
        items = [{'stock_item_id': self.stock.pk, 'quantity': 3}] * 2
        self.assertEqual(self.options(items=items).status_code, 400)
        ProductStock.objects.filter(pk=self.stock.pk).update(reserved_qty=5)
        self.assertEqual(self.options().status_code, 400)

    def test_disabling_route_is_rechecked_at_checkout(self):
        point = self.create_pickup_point(self.customer, self.city)
        route = self.connect_pickup_point(self.warehouse, point)
        self.assertEqual(len(self.options().json()['network_pickup_points']), 1)
        route.is_active = False
        route.save(update_fields=['is_active'])
        with self.assertRaises(ValidationError):
            place_order(
                customer=self.customer,
                city=self.city,
                delivery_method='network_pickup_point',
                lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
                network_pickup_point=point,
            )

    def test_missing_store_route_rejected_even_for_same_seller(self):
        other_city = self.create_city(2)
        branch = self.store.seller_branch
        from seller.models import Store

        detached = Store.objects.create(
            seller_branch=branch, name='Detached', address='Detached', location=other_city.location
        )
        with self.assertRaises(ValidationError):
            place_order(
                customer=self.customer,
                city=self.city,
                delivery_method='pickup_point',
                lines=[OrderLine(stock_item_id=self.stock.pk, quantity=1)],
                store=detached,
            )

    def test_delivery_estimate_uses_same_route_validation(self):
        point = self.create_pickup_point(self.customer, self.city)
        response = self.client.post(
            '/api/orders/checkout/delivery-estimate',
            content_type='application/json',
            data=json.dumps(
                {
                    'city_id': self.city.pk,
                    'delivery_method': 'network_pickup_point',
                    'network_pickup_point_id': point.pk,
                    'items': [{'stock_item_id': self.stock.pk, 'quantity': 1}],
                }
            ),
            secure=True,
        )
        self.assertEqual(response.status_code, 400)

    def test_store_route_allows_another_city_of_same_seller(self):
        other_city = self.create_city(2)
        _, _, other_store = self.create_seller_stack(self.create_user(3), other_city, 2)
        other_store.seller_branch.seller = self.seller
        other_store.seller_branch.save(update_fields=['seller'])
        route = WarehouseStoreRoute(warehouse=self.warehouse, store=other_store, transit_minutes=120)
        route.full_clean()
        route.save()
        self.assertTrue(route.pk)

    def test_store_route_rejects_different_seller(self):
        _, _, other_store = self.create_seller_stack(self.create_user(3), self.city, 2)
        with self.assertRaises(ValidationError):
            WarehouseStoreRoute(warehouse=self.warehouse, store=other_store, transit_minutes=120).full_clean()
