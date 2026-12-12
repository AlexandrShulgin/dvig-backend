from time import sleep, monotonic
from importlib import import_module
from threading import Event
from concurrent.futures import ThreadPoolExecutor

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.db.models import F
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point

from seller.models import Seller, Warehouse
from catalog.models import Brand, Product, PartType, ProductStock
from catalog.services import release_stock, reserve_stock
from tests.helpers.warehouse import warehouse_test_city


def make_inventory():
    owner = get_user_model().objects.create_user(username='availability', phone='+79990004581')
    seller = Seller.objects.create(
        owner=owner, name='Availability', slug='availability', inn='7707083902', kpp='770701001', ogrn='1027700142902'
    )
    part_type = PartType.objects.select_related('category').first()
    if part_type is None:
        from catalog.models import Category

        category = Category.add_root(name='Тест', slug='test')
        part_type = PartType.objects.create(category=category, name='Тест', slug='test')
    product = Product.objects.create(
        seller=seller,
        brand=Brand.objects.create(name='Availability', slug='availability'),
        category=part_type.category,
        part_type=part_type,
        sku='AV-1',
        name='Наличие',
        slug='availability',
    )
    stocks = []
    for number, price in enumerate([100, 200]):
        warehouse = Warehouse.objects.create(
            city=warehouse_test_city(),
            name=f'Stock {number}',
            address='Екатеринбург',
            location=Point(60.6, 56.8, srid=4326),
        )
        stocks.append(
            ProductStock.objects.create(product=product, warehouse=warehouse, qty=5, price=price, wholesale_price=50)
        )
    return product, *stocks


class ProductAvailabilityTests(TestCase):
    def setUp(self):
        self.product, self.cheap, self.expensive = make_inventory()

    def assert_availability(self, price):
        self.product.refresh_from_db()
        self.assertEqual(self.product.min_price, price)
        self.assertEqual(self.product.in_stock, price is not None)

    def test_reservation_selects_next_price_and_release_restores_cheapest(self):
        reserve_stock(self.cheap, 5)
        self.assert_availability(200)
        reserve_stock(self.expensive, 5)
        self.assert_availability(None)
        self.assertFalse(ProductStock.objects.available().exists())
        release_stock(self.cheap, 1)
        self.assert_availability(100)
        self.assertEqual(list(ProductStock.objects.available()), [self.cheap])

    def test_catalog_stock_list_and_materialized_price_agree(self):
        from catalog.controllers import ProductController

        ProductStock.objects.filter(pk=self.cheap.pk).update(reserved_qty=5)
        product = ProductController._product_list_queryset().get(pk=self.product.pk)
        self.assertEqual(product.min_price, 200)
        self.assertEqual(list(product.stock_items.all()), [self.expensive])

    def test_bulk_reservations_and_overreservation_hide_stock(self):
        ProductStock.objects.filter(product=self.product).update(reserved_qty=F('qty'))
        self.assert_availability(None)
        ProductStock.objects.filter(pk=self.cheap.pk).update(reserved_qty=10)
        self.assert_availability(None)
        self.assertFalse(ProductStock.objects.available().exists())

    def test_unknown_quantity_and_disabled_stock_are_unavailable(self):
        ProductStock.objects.filter(pk=self.cheap.pk).update(qty=None)
        ProductStock.objects.filter(pk=self.expensive.pk).update(is_active=False)
        self.assert_availability(None)
        self.assertFalse(ProductStock.objects.available().exists())

    def test_invalid_requested_quantity_is_rejected(self):
        for quantity in [0, -1]:
            with self.assertRaises(ValueError):
                ProductStock.objects.available(quantity=quantity)
        ProductStock.objects.filter(pk=self.cheap.pk).update(reserved_qty=3)
        self.assertEqual(list(ProductStock.objects.available(quantity=3)), [self.expensive])

    def test_delete_and_warehouse_reactivation_refresh_summary(self):
        self.cheap.delete()
        self.assert_availability(200)
        self.expensive.warehouse.is_active = False
        self.expensive.warehouse.save(update_fields=['is_active'])
        self.assert_availability(None)
        self.expensive.warehouse.is_active = True
        self.expensive.warehouse.save(update_fields=['is_active'])
        self.assert_availability(200)

    def test_moving_stock_refreshes_both_products(self):
        other = Product.objects.create(
            seller=self.product.seller,
            brand=self.product.brand,
            category=self.product.category,
            part_type=self.product.part_type,
            sku='AV-2',
            name='Другой',
            slug='other',
        )
        ProductStock.objects.filter(pk=self.cheap.pk).update(product=other)
        self.assert_availability(200)
        other.refresh_from_db()
        self.assertEqual(other.min_price, 100)

    def test_conflict_upsert_uses_final_batch_state_and_existing_reservation(self):
        reserve_stock(self.cheap, 5)
        rows = [
            ProductStock(product=self.product, warehouse=stock.warehouse, qty=5, price=price, wholesale_price=50)
            for stock, price in [(self.cheap, 50), (self.expensive, 300)]
        ]
        ProductStock.objects.bulk_create(
            rows, update_conflicts=True, unique_fields=['product', 'warehouse'], update_fields=['qty', 'price']
        )
        self.assert_availability(300)
        self.cheap.refresh_from_db()
        self.assertEqual(self.cheap.reserved_qty, 5)

    def test_rollback_restores_reservations_and_summary(self):
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                ProductStock.objects.filter(product=self.product).update(reserved_qty=5)
                self.assert_availability(None)
                raise RuntimeError('rollback')
        self.assert_availability(100)
        self.cheap.refresh_from_db()
        self.assertEqual(self.cheap.available_qty, 5)

    def test_stock_triggers_are_statement_level(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgtype & 1 FROM pg_trigger WHERE tgrelid = 'catalog_productstock'::regclass "
                "AND tgname LIKE 'catalog_productstock_%availability_trigger'"
            )
            self.assertEqual(cursor.fetchall(), [(0,), (0,), (0,)])

    def test_migration_reverses_and_backfills_existing_reserved_products(self):
        migration = import_module('catalog.migrations.0022_batch_available_stock_refresh')
        ProductStock.objects.filter(product=self.product).update(reserved_qty=5)
        with connection.cursor() as cursor:
            cursor.execute(migration.REVERSE_SQL)
            self.assert_availability(100)
            cursor.execute(migration.FORWARD_SQL)
            self.assert_availability(None)


class ConcurrentAvailabilityTests(TransactionTestCase):
    def test_two_warehouses_cannot_overwrite_summary_with_stale_snapshot(self):
        """Проверяет пересчёт после реального ожидания блокировки товара двумя транзакциями"""
        product, first, second = make_inventory()
        first_ready, second_ready, release_first = Event(), Event(), Event()
        backend_ids = {}

        def reserve_in_transaction(stock_id, ready, *, wait=False):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '10s'")
                        cursor.execute('SELECT pg_backend_pid()')
                        backend_ids[stock_id] = cursor.fetchone()[0]
                    stock = ProductStock.objects.select_for_update().get(pk=stock_id)
                    if not wait:
                        ready.set()
                    reserve_stock(stock, 5)
                    if wait:
                        ready.set()
                        if not release_first.wait(10):
                            raise RuntimeError('Тест не освободил первую транзакцию')
            finally:
                connections['default'].close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(reserve_in_transaction, first.pk, first_ready, wait=True)
            try:
                self.assertTrue(first_ready.wait(10))
                second_result = pool.submit(reserve_in_transaction, second.pk, second_ready)
                self.assertTrue(second_ready.wait(10))
                deadline = monotonic() + 5
                blocked = False
                while monotonic() < deadline:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [backend_ids[second.pk]])
                        blocked = backend_ids[first.pk] in cursor.fetchone()[0]
                    if blocked:
                        break
                    sleep(0.01)
                self.assertTrue(blocked, 'Вторая транзакция должна ожидать первую')
            finally:
                release_first.set()
            first_result.result(timeout=10)
            second_result.result(timeout=10)
        product.refresh_from_db()
        self.assertIsNone(product.min_price)
        self.assertFalse(product.in_stock)
