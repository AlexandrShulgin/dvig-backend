from datetime import time

from django.test import override_settings
from django.contrib.gis.geos import Point

from order.models import OrderStatusChoices, DeliveryTypeChoices
from seller.models import WarehouseDeliverySchedule
from order.services import OrderLine, place_order
from tests.order.test_app import OrderTestBase
from transport_companies.common.models import CarrierPickupPoint


@override_settings(API_THROTTLE_ENABLED=False)
class ChangePickupPointTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.old = self.create_pickup_point(self.create_user(2), self.city)
        self.target = self.create_pickup_point(self.old.owner, self.city, 2)
        self.orders = []
        self.warehouses = []
        for index in (3, 4):
            seller, warehouse, _ = self.create_seller_stack(self.create_user(index), self.city, index)
            self.warehouses.append(warehouse)
            stock = self.create_stock(self.create_product(seller, index), warehouse)
            self.connect_pickup_point(warehouse, self.old)
            self.orders.append(
                place_order(
                    customer=self.customer,
                    city=self.city,
                    delivery_method=DeliveryTypeChoices.NETWORK_PICKUP_POINT,
                    network_pickup_point=self.old,
                    lines=[OrderLine(stock_item_id=stock.pk, quantity=1)],
                )
            )
            WarehouseDeliverySchedule.objects.create(
                warehouse=warehouse,
                pickup_point=self.target,
                weekday=1,
                delivery_window_start=time(9),
                delivery_window_end=time(18),
                order_cutoff_time=time(8),
            )
        self.client.force_login(self.customer)

    def change(self, **updates):
        data = {'order_ids': [order.pk for order in self.orders], 'network_pickup_point_id': self.target.pk}
        data.update(updates)
        return self.client.post('/api/orders/pickup-point', data, content_type='application/json', secure=True)

    def assert_unchanged(self):
        for order in self.orders:
            order.refresh_from_db()
            self.assertEqual(order.network_pickup_point_id, self.old.pk)
            self.assertEqual(order.fulfillment_units.get().network_pickup_point_id, self.old.pk)

    def test_all_seller_orders_and_units_move_together(self):
        response = self.change()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()['orders']), 2)
        for order in self.orders:
            order.refresh_from_db()
            self.assertEqual(order.network_pickup_point_id, self.target.pk)
            self.assertEqual(order.fulfillment_units.get().network_pickup_point_id, self.target.pk)
            self.assertTrue(order.delivery_quote_confirmed)

    def test_one_unreachable_seller_prevents_entire_group_change(self):
        WarehouseDeliverySchedule.objects.filter(warehouse=self.warehouses[1]).update(is_active=False)
        self.assertEqual(self.change().status_code, 400)
        self.assert_unchanged()

    def test_confirmed_foreign_and_missing_orders_cannot_be_changed(self):
        order = self.orders[1]
        for updates in ({'status': OrderStatusChoices.CONFIRMED}, {'customer_id': self.old.owner_id}):
            with self.subTest(updates=updates):
                type(order).objects.filter(pk=order.pk).update(**updates)
                self.assertEqual(self.change().status_code, 400)
                self.assert_unchanged()
                type(order).objects.filter(pk=order.pk).update(status=OrderStatusChoices.NEW, customer=self.customer)
        self.assertEqual(self.change(order_ids=[self.orders[0].pk, 999999999999]).status_code, 400)
        self.assert_unchanged()

    def test_closed_point_and_ambiguous_destination_rejected(self):
        self.target.is_active = False
        self.target.save()
        self.assertEqual(self.change().status_code, 400)
        self.assertEqual(self.change(carrier_pickup_point_id=1).status_code, 400)
        self.assertEqual(self.change(network_pickup_point_id=None).status_code, 400)
        self.assert_unchanged()

    def test_payment_and_moved_units_block_changes(self):
        from payment.models import OrderPayment

        order = self.orders[1]
        payment = OrderPayment.objects.create(order=order, amount=1000)
        self.assertEqual(self.change().status_code, 400)
        self.assert_unchanged()
        payment.delete()
        order.fulfillment_units.update(status='in_transit')
        self.assertEqual(self.change().status_code, 400)
        self.assert_unchanged()

    def test_authentication_required(self):
        self.client.logout()
        self.assertIn(self.change().status_code, (401, 403))

    def test_carrier_point_allows_unknown_eta_and_keeps_consolidation_point(self):
        from pickup.models import PickupPointWorkingHours
        from seller.models import WarehouseWorkingHours
        from transport_companies.common.models import DeliveryRoute

        self.old.assembly_minutes = 0
        self.old.save()
        for day in range(1, 8):
            PickupPointWorkingHours.objects.create(
                pickup_point=self.old,
                weekday=day,
                opens_at=time(0),
                closes_at=time(23, 59),
            )
            for warehouse in self.warehouses:
                WarehouseWorkingHours.objects.create(
                    warehouse=warehouse,
                    weekday=day,
                    opens_at=time(0),
                    closes_at=time(23, 59),
                )
        for warehouse in self.warehouses:
            warehouse.preparation_minutes = 0
            warehouse.save()
            WarehouseDeliverySchedule.objects.create(
                warehouse=warehouse,
                pickup_point=self.old,
                weekday=1,
                delivery_window_start=time(9),
                delivery_window_end=time(18),
                order_cutoff_time=time(8),
            )
        for order in self.orders:
            type(order).objects.filter(pk=order.pk).update(
                delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
                transport_company_code='dellin',
                delivery_address='Старый адрес',
            )
        point = CarrierPickupPoint.objects.create(
            carrier_code='dellin',
            external_code='1',
            city=self.city,
            name='Терминал',
            address='Новый адрес',
            location=Point(60, 56, srid=4326),
        )
        params = {'network_pickup_point_id': None, 'carrier_pickup_point_id': point.pk}
        response = self.change(**params)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['orders'][0]['delivery_estimate_snapshot']['missing_reasons'])
        DeliveryRoute.objects.create(
            carrier_code='dellin',
            from_city=self.city,
            to_city=self.city,
            period_min_days=1,
            period_max_days=3,
            handoff_minutes=60,
        )
        response = self.change(**params)
        self.assertEqual(response.status_code, 200, response.content)
        for order in self.orders:
            order.refresh_from_db()
            self.assertEqual(order.network_pickup_point_id, self.old.pk)
            self.assertEqual(order.carrier_pickup_point_id, point.pk)
            self.assertEqual(order.delivery_destination_snapshot['address'], 'Новый адрес')
            self.assertIsNone(order.delivery_address)
            self.assertTrue(order.delivery_quote_confirmed)


@override_settings(
    API_THROTTLE_ENABLED=False,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class NearbyPickupPointsTests(OrderTestBase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.city = self.create_city()
        self.owner = self.create_user(1)
        self.near = self.create_pickup_point(self.owner, self.city)
        self.near.location = Point(60, 56, srid=4326)
        self.near.save()
        far = self.create_pickup_point(self.owner, self.city, 2)
        far.location = Point(60, 57, srid=4326)
        far.save()
        closed = self.create_pickup_point(self.owner, self.city, 3)
        closed.location = self.near.location
        closed.is_active = False
        closed.save()

    def test_radius_in_metres_and_own_points_remain_separate(self):
        middle = self.create_pickup_point(self.owner, self.city, 4)
        middle.location = Point(60, 56.45, srid=4326)
        middle.save()
        response = self.client.get('/api/pickup/pickup_points', {'latitude': 56, 'longitude': 60}, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([point['id'] for point in response.json()], [self.near.pk, middle.pk])
        self.assertFalse(CarrierPickupPoint.objects.exists())

    def test_coordinates_are_validated_as_a_pair(self):
        for params in (
            {'latitude': 56},
            {'longitude': 60},
            {'latitude': 91, 'longitude': 60},
            {'latitude': 56, 'longitude': 'nan'},
            {'latitude': 56, 'longitude': 181},
        ):
            with self.subTest(params=params):
                response = self.client.get('/api/pickup/pickup_points', params, secure=True)
                self.assertEqual(response.status_code, 422)

    def test_city_filter_is_optional_and_backwards_compatible(self):
        response = self.client.get('/api/pickup/pickup_points', {'city_id': self.city.pk}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 2)
