from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.contrib.gis.geos import Point

from seller.models import Store, Warehouse, SellerBranch, WarehouseStoreRoute
from catalog.models import ProductStock
from tests.order.test_app import OrderTestBase


class CityAvailabilityTests(OrderTestBase):
    def setUp(self):
        self.city = self.create_city(1)
        self.seller, self.warehouse, self.store = self.create_seller_stack(self.create_user(1), self.city, 1)
        self.product = self.create_product(self.seller)
        self.local = self.create_stock(self.product, self.warehouse, qty=0, price=9000)
        self.near_city = self.create_city(2)
        self.far_city = self.create_city(3)
        self.near, self.near_store = self.remote_stock(self.near_city, 'near', price=2000)
        self.far, self.far_store = self.remote_stock(self.far_city, 'far', price=500)

    def remote_stock(self, city, name, *, price):
        branch = SellerBranch.objects.create(seller=self.seller, city=city)
        warehouse = Warehouse.objects.create(
            city=branch.city, seller_branch=branch, name=name, address=name, location=city.location
        )
        store = Store.objects.create(
            seller_branch=branch, warehouse=warehouse, name=name, address=name, location=city.location
        )
        return self.create_stock(self.product, warehouse, qty=5, price=price), store

    def listing(self, **params):
        response = self.client.get('/api/catalog/products', {'city_id': self.city.pk, **params}, secure=True)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_nearest_city_wins_over_cheaper_distant_city(self):
        result = self.listing()['results'][0]
        self.assertEqual(result['selected_offer']['stock_item_id'], self.near.pk)
        self.assertEqual(result['min_price'], 2000)
        self.assertEqual(result['global_min_price'], 500)
        self.assertEqual(result['selected_offer']['city']['id'], self.near_city.pk)
        self.assertFalse(result['selected_offer']['is_local'])
        self.assertEqual(result['selected_offer']['receiving_methods'], [])
        self.assertGreater(result['selected_offer']['distance_km'], 0)

    def test_local_stock_has_priority_even_when_more_expensive(self):
        ProductStock.objects.filter(pk=self.local.pk).update(qty=1)
        offer = self.listing()['results'][0]['selected_offer']
        self.assertEqual(offer['stock_item_id'], self.local.pk)
        self.assertTrue(offer['is_local'])

    def test_reserved_quantity_and_requested_quantity_select_sufficient_stock(self):
        ProductStock.objects.filter(pk=self.near.pk).update(reserved_qty=4)
        self.assertEqual(self.listing(quantity=2)['results'][0]['selected_offer']['stock_item_id'], self.far.pk)

    def test_search_filters_and_facets_use_selected_offer_price(self):
        self.assertEqual(self.listing(price_max=1000)['count'], 0)
        response = self.client.get(
            '/api/catalog/products/search',
            {'city_id': self.city.pk, 'query': self.product.sku, 'price_min': 1500},
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['min_price'], 2000)
        facets = self.client.get('/api/catalog/facets', {'city_id': self.city.pk}, secure=True)
        self.assertEqual(facets.status_code, 200)
        self.assertEqual(facets.json()['price'], {'min': 2000, 'max': 2000})

    def test_price_sort_cursor_uses_selected_price(self):
        second = self.create_product(self.seller, 2)
        self.create_stock(second, self.warehouse, price=1500)
        first = self.listing(sort='price', page_size=1)
        self.assertEqual(first['results'][0]['id'], second.pk)
        response = self.client.get(first['next'], secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['id'], self.product.pk)

    def test_detail_and_stocks_agree_on_selected_offer(self):
        detail = self.client.get(f'/api/catalog/products/{self.product.pk}', {'city_id': self.city.pk}, secure=True)
        self.assertEqual(detail.status_code, 200)
        stocks = self.client.get(
            f'/api/catalog/products/{self.product.pk}/stocks', {'city_id': self.city.pk}, secure=True
        )
        self.assertEqual(stocks.status_code, 200)
        self.assertEqual(stocks.json()[0]['stock_item_id'], detail.json()['selected_offer']['stock_item_id'])
        self.assertEqual(stocks.json()[0]['city']['id'], self.near_city.pk)

    def test_no_radius_limit_and_countrywide_fallback(self):
        ProductStock.objects.filter(pk=self.near.pk).update(qty=0)
        self.far_city.location = Point(131.9, 43.1, srid=4326)
        self.far_city.save(update_fields=['location'])
        self.assertEqual(self.listing()['results'][0]['selected_offer']['stock_item_id'], self.far.pk)

    def test_missing_or_inactive_pickup_does_not_advertise_an_offer(self):
        Store.objects.filter(pk__in=[self.near_store.pk, self.far_store.pk]).update(is_active=False)
        result = self.listing()['results'][0]
        self.assertIsNone(result['selected_offer'])
        self.assertIsNone(result['min_price'])
        self.assertFalse(result['in_stock'])
        self.assertEqual(self.listing(in_stock=True)['count'], 0)

    def test_foreign_seller_store_is_not_a_pickup_option(self):
        _other, _, other_store = self.create_seller_stack(self.create_user(2), self.city, 2)
        Store.objects.filter(pk__in=[self.near_store.pk, self.far_store.pk]).update(is_active=False)
        WarehouseStoreRoute.objects.create(warehouse=self.near.warehouse, store=other_store, transit_minutes=10)
        self.assertIsNone(self.listing()['results'][0]['selected_offer'])

    def test_stock_and_receiving_cities_can_differ(self):
        WarehouseStoreRoute.objects.create(warehouse=self.near.warehouse, store=self.store, transit_minutes=90)
        offer = self.listing()['results'][0]['selected_offer']
        self.assertEqual(offer['city']['id'], self.near_city.pk)
        self.assertEqual(offer['receiving_city']['id'], self.city.pk)
        self.assertEqual(offer['store_id'], self.store.pk)
        self.assertTrue(offer['requires_transfer'])

    def test_without_city_legacy_price_is_unchanged(self):
        response = self.client.get('/api/catalog/products', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'][0]['min_price'], 500)
        self.assertIsNone(response.json()['results'][0]['selected_offer'])

    def test_invalid_city_and_quantity_are_rejected(self):
        self.assertEqual(self.client.get('/api/catalog/products', {'city_id': 99999999}, secure=True).status_code, 404)
        self.assertEqual(
            self.client.get('/api/catalog/products', {'city_id': self.city.pk, 'quantity': 0}, secure=True).status_code,
            422,
        )

    def test_query_count_does_not_grow_per_product(self):
        self.listing()
        with CaptureQueriesContext(connection) as one:
            self.listing()
        for i in range(2, 7):
            product = self.create_product(self.seller, i)
            self.create_stock(product, self.warehouse)
        with CaptureQueriesContext(connection) as many:
            self.listing()
        self.assertEqual(len(many), len(one))

    def test_virtual_stock_without_city_uses_warehouse_coordinates(self):
        virtual = Warehouse.objects.create(
            city=self.city,
            name='Virtual',
            warehouse_type='virtual',
            supplier_code='autotrade',
            address='Virtual',
            location=self.city.location,
        )
        stock = self.create_stock(self.product, virtual, price=700)
        WarehouseStoreRoute.objects.create(warehouse=virtual, store=self.store, transit_minutes=120)
        offer = self.listing()['results'][0]['selected_offer']
        self.assertEqual(offer['stock_item_id'], stock.pk)
        self.assertIsNone(offer['city'])
        self.assertFalse(offer['is_local'])
        self.assertEqual(offer['receiving_city']['id'], self.city.pk)

    def test_network_pickup_route_is_enough_without_store(self):
        Store.objects.filter(pk__in=[self.near_store.pk, self.far_store.pk]).update(is_active=False)
        point = self.create_pickup_point(self.seller.owner, self.near_city)
        self.connect_pickup_point(self.near.warehouse, point)
        offer = self.listing()['results'][0]['selected_offer']
        self.assertEqual(offer['stock_item_id'], self.near.pk)
        self.assertEqual(offer['receiving_methods'], [])
        self.assertEqual(offer['network_pickup_point_id'], point.pk)

    def test_foreign_country_is_not_used_for_countrywide_fallback(self):
        from geo.models import City, Region, Country

        country = Country.objects.create(name='Другая страна', iso_code='BY')
        region = Region.objects.create(
            name='Другая область', iso_code='BY-TEST', country=country, district=self.city.region.district
        )
        foreign = City.objects.create(name='Другой город', region=region, location=self.city.location)
        self.remote_stock(foreign, 'foreign', price=10)
        self.assertEqual(self.listing()['results'][0]['selected_offer']['stock_item_id'], self.near.pk)

    def test_selected_stock_is_rechecked_after_city_ranking(self):
        from catalog.models import Product
        from catalog.availability import with_city_offer, attach_selected_offers

        for change in ({'is_active': False}, {'reserved_qty': 4}, {'qty': None}):
            with self.subTest(change=change):
                ProductStock.objects.filter(pk=self.near.pk).update(is_active=True, reserved_qty=0, qty=5)
                products = list(with_city_offer(Product.objects.filter(pk=self.product.pk), city=self.city, quantity=2))
                self.assertEqual(products[0].selected_stock_id, self.near.pk)
                ProductStock.objects.filter(pk=self.near.pk).update(**change)
                attach_selected_offers(products, city=self.city, quantity=2)
                self.assertIsNone(products[0].selected_offer)
                self.assertIsNone(products[0].offer_price)
