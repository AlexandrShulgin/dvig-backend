from decimal import Decimal, ROUND_CEILING
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, SimpleTestCase
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.contrib.gis.geos import Point

from httpx import Request, Response

from geo.models import City, Region, Country, District
from order.models import Order, OrderItem, DeliveryTypeChoices
from seller.models import Seller, Warehouse, SellerBranch, WarehouseTypeChoices
from catalog.models import Brand, Product, Category, PartType
from suppliers.base import get_supplier_provider, SupplierOrderPlacement
from suppliers.pricing import calc_price
from suppliers.services import (
    place_supplier_order,
    change_supplier_order_status,
    SupplierOrderTransitionError,
    create_supplier_orders_for_order,
)
from suppliers.common.models import SupplierOrderStatusChoices
from suppliers.rossko.client import RosskoClient


User = get_user_model()


class CalcPriceTests(SimpleTestCase):
    """Тесты расчёта розничной цены по формуле AutoTrade

    Цена до скидки: ceil(цена_поставщика × 1.23 / 0.93)
    Цена со скидкой: ceil(цена_до_скидки × 0.93)
    """

    def test_price_without_wholesale_returns_none(self):
        self.assertIsNone(calc_price(None))

    def test_price_with_zero_wholesale_returns_zero(self):
        result = calc_price(0)
        self.assertEqual(result.price, 0)
        self.assertEqual(result.price_before_discount, 0)

    def test_price_with_negative_wholesale_returns_zero(self):
        result = calc_price(-50)
        self.assertEqual(result.price, 0)
        self.assertEqual(result.price_before_discount, 0)

    def test_price_applies_markup_and_discount(self):
        cases = [
            (100, 133, 124),
            (150, 199, 186),
            (299, 396, 369),
            (300, 397, 370),
            (500, 662, 616),
            (999, 1322, 1230),
            (1000, 1323, 1231),
            (5000, 6613, 6151),
            (14999, 19838, 18450),
            (15000, 19839, 18451),
            (19999, 26451, 24600),
            (20000, 26452, 24601),
            (24999, 33064, 30750),
            (25000, 33065, 30751),
            (100000, 132259, 123001),
        ]
        for wholesale, expected_pre, expected_discounted in cases:
            with self.subTest(wholesale=wholesale):
                result = calc_price(wholesale)
                self.assertEqual(result.price_before_discount, expected_pre)
                self.assertEqual(result.price, expected_discounted)

    def test_price_before_discount_is_always_higher_than_discounted(self):
        for wholesale in (100, 500, 1000, 5000, 10000, 50000, 100000):
            with self.subTest(wholesale=wholesale):
                result = calc_price(wholesale)
                self.assertGreater(result.price_before_discount, result.price)
                expected_discounted = int(
                    (result.price_before_discount * Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)
                )
                self.assertEqual(result.price, expected_discounted)

    def test_price_accepts_string_and_decimal(self):
        result = calc_price('1500')
        self.assertEqual(result.price_before_discount, 1984)
        self.assertEqual(result.price, 1846)
        result = calc_price(Decimal(2500))
        self.assertEqual(result.price_before_discount, 3307)
        self.assertEqual(result.price, 3076)

    def test_price_invalid_string_returns_none(self):
        self.assertIsNone(calc_price('abc'))

    def test_price_discount_is_exactly_seven_percent(self):
        """Проверяет что скидка составляет ровно 7% от цены до скидки"""
        result = calc_price(10000)
        expected_discounted = int(
            (result.price_before_discount * Decimal('0.93')).to_integral_value(rounding=ROUND_CEILING)
        )
        self.assertEqual(result.price, expected_discounted)


class RosskoClientTests(SimpleTestCase):
    def test_response_auth_cookie_is_session(self):
        response = Response(
            200,
            headers={'Set-Cookie': 'auth=test-session; Path=/; HttpOnly'},
            request=Request('GET', 'https://ekb.rossko.ru'),
        )

        self.assertEqual(RosskoClient._get_response_session(response), 'test-session')

    def test_delivery_schema_uses_new_cart_parameter(self):
        with (
            patch.object(RosskoClient, 'get_proxy', return_value=None),
        ):
            client = RosskoClient(initialize_session=False, use_proxy=False)

        try:
            with patch.object(client, 'request_json', return_value={}) as request_json:
                self.assertEqual(client.delivery_schema(), {})

            request_json.assert_called_once_with(
                'https://productcard.rossko.ru/api/Delivery/GetDeliverySchema',
                params={'newCart': 'true'},
            )
        finally:
            client.close()


class SupplierOrderServiceTests(TestCase):
    """Тесты дропшиппинг-контура: создание и оформление заказов поставщикам"""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='supplier-owner',
            email='supplier-owner@example.com',
            phone='+79990003001',
        )
        self.customer = User.objects.create_user(
            username='supplier-customer',
            email='supplier-customer@example.com',
            phone='+79990003002',
        )

        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Уральский')
        region, _ = Region.objects.get_or_create(
            country=country, district=district, name='Свердловская область', iso_code='RU-SVE'
        )
        self.city = City.objects.create(
            region=region, name='Екатеринбург', location=Point(x=60.6057, y=56.8389, srid=settings.SRID)
        )

        self.seller = Seller.objects.create(
            owner=self.owner,
            name='Supplier Test Seller',
            slug='supplier-test-seller',
            inn='7707083901',
            ogrn='1027700142901',
        )
        self.branch = SellerBranch.objects.create(seller=self.seller, city=self.city)
        self.own_warehouse = Warehouse.objects.create(
            city=self.branch.city,
            seller_branch=self.branch,
            name='Own warehouse',
            address='Own warehouse address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        self.virtual_warehouse = Warehouse.objects.create(
            city=self.branch.city,
            warehouse_type=WarehouseTypeChoices.VIRTUAL,
            supplier_code='japancar',
            name='JapanCar virtual',
            address='JapanCar virtual address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )

        brand = Brand.objects.create(name='Supplier Brand', slug='supplier-brand')
        category = Category.add_root(name='Supplier Category', slug='supplier-category')
        part_type = PartType.objects.create(category=category, name='Supplier Part', slug='supplier-part')
        self.virtual_product = Product.objects.create(
            seller=self.seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku='VIRT-1',
            name='Virtual product',
            slug='virtual-product',
        )
        self.own_product = Product.objects.create(
            seller=self.seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku='OWN-1',
            name='Own product',
            slug='own-product',
        )

        self.order = Order.objects.create(
            customer=self.customer,
            city=self.city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
            transport_company_code='cdek',
            delivery_address='Test address',
        )
        self.virtual_item = OrderItem.objects.create(
            order=self.order,
            warehouse=self.virtual_warehouse,
            product=self.virtual_product,
            quantity=2,
            retail_price_snapshot=1000,
            wholesale_price_snapshot=600,
        )
        self.own_item = OrderItem.objects.create(
            order=self.order,
            warehouse=self.own_warehouse,
            product=self.own_product,
            quantity=1,
            retail_price_snapshot=500,
            wholesale_price_snapshot=300,
        )

    def test_create_supplier_orders_groups_virtual_items(self):
        """Черновики создаются только по позициям виртуальных складов."""

        supplier_orders = create_supplier_orders_for_order(self.order, created_by=self.owner)

        self.assertEqual(len(supplier_orders), 1)
        supplier_order = supplier_orders[0]
        self.assertEqual(supplier_order.supplier_code, 'japancar')
        self.assertEqual(supplier_order.status, SupplierOrderStatusChoices.DRAFT)

        items = list(supplier_order.items.all())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].order_item_id, self.virtual_item.pk)
        self.assertEqual(items[0].article, 'VIRT-1')
        self.assertEqual(items[0].quantity, 2)
        self.assertEqual(items[0].purchase_price, 600)

    def test_create_supplier_orders_is_idempotent(self):
        """Повторный вызов не создаёт дубликаты для уже охваченных позиций."""

        first = create_supplier_orders_for_order(self.order)
        second = create_supplier_orders_for_order(self.order)

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_create_supplier_orders_treats_processing_as_active(self):
        """Processing-заказ уже охватывает позиции и не даёт создать дубль."""

        (supplier_order,) = create_supplier_orders_for_order(self.order)
        supplier_order.status = SupplierOrderStatusChoices.PROCESSING
        supplier_order.save(update_fields=['status', 'updated_at'])

        self.assertEqual(create_supplier_orders_for_order(self.order), [])

    def test_place_supplier_order_without_provider_goes_to_manual_queue(self):
        """Поставщик без провайдера уходит в очередь ручного оформления."""

        self.assertIsNone(get_supplier_provider('japancar'))

        (supplier_order,) = create_supplier_orders_for_order(self.order)
        result = place_supplier_order(supplier_order, user=self.owner)

        self.assertEqual(result.status, SupplierOrderStatusChoices.MANUAL_QUEUE)
        self.assertEqual(result.external_id, '')

    def test_autotrade_provider_is_registered(self):
        """Провайдер AutoTrade обнаруживается через registry."""

        provider = get_supplier_provider('autotrade')

        self.assertIsNotNone(provider)
        self.assertEqual(provider.code, 'autotrade')

    def test_place_supplier_order_marks_processing_before_api_call_and_sends(self):
        """API-оформление проходит через промежуточный статус processing."""

        class Provider:
            is_configured = True

            def __init__(self):
                self.seen_status = None

            def create_order(self, supplier_order):
                supplier_order.refresh_from_db()
                self.seen_status = supplier_order.status
                return SupplierOrderPlacement(external_id='AT-123', raw_response={'ok': True})

        provider = Provider()
        (supplier_order,) = create_supplier_orders_for_order(self.order)

        with patch('suppliers.services.get_supplier_provider', return_value=provider):
            result = place_supplier_order(supplier_order, user=self.owner)

        self.assertEqual(provider.seen_status, SupplierOrderStatusChoices.PROCESSING)
        self.assertEqual(result.status, SupplierOrderStatusChoices.SENT)
        self.assertEqual(result.external_id, 'AT-123')
        self.assertEqual(result.response_data, {'ok': True})

    def test_place_supplier_order_rejects_duplicate_processing_order(self):
        """Повторный запуск не вызывает API, если заказ уже оформляется."""

        class Provider:
            is_configured = True

            def create_order(self, supplier_order):
                raise AssertionError('API should not be called for processing order')

        (supplier_order,) = create_supplier_orders_for_order(self.order)
        supplier_order.status = SupplierOrderStatusChoices.PROCESSING
        supplier_order.save(update_fields=['status', 'updated_at'])

        with patch('suppliers.services.get_supplier_provider', return_value=Provider()):
            with self.assertRaises(ValidationError):
                place_supplier_order(supplier_order, user=self.owner)

    def test_supplier_order_transition_rules(self):
        """Недопустимые переходы статуса заказа поставщику запрещены."""

        (supplier_order,) = create_supplier_orders_for_order(self.order)

        with self.assertRaises(SupplierOrderTransitionError):
            change_supplier_order_status(supplier_order, SupplierOrderStatusChoices.RECEIVED)

        change_supplier_order_status(supplier_order, SupplierOrderStatusChoices.SENT)
        supplier_order.refresh_from_db()
        self.assertEqual(supplier_order.status, SupplierOrderStatusChoices.SENT)
        self.assertIsNotNone(supplier_order.sent_at)
