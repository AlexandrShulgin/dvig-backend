from django.test import TestCase
from django.contrib.auth import get_user_model
from django.contrib.admin import AdminSite
from django.contrib.gis.geos import Point

from core.admin import UserAdmin
from geo.models import City, Region, Country, District
from order.models import Order, OrderItem, OrderStatusChoices, OrderItemStatusChoices
from seller.models import Seller, Warehouse
from catalog.models import Product, Category, PartType


class UserBuyoutAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='buyout', phone='+79990009100')
        country = Country.objects.create(name='Россия', iso_code='RU')
        region = Region.objects.create(
            country=country, district=District.objects.create(name='Округ'), name='Регион', iso_code='RU-TST'
        )
        city = City.objects.create(region=region, name='Город', slug='buyout-city', location=Point(60, 56))
        seller = Seller.objects.create(owner=cls.user, name='Продавец', slug='buyout-seller')
        warehouse = Warehouse.objects.create(city=city, name='Склад', address='Адрес', location=Point(60, 56))
        category = Category.add_root(name='Категория', slug='buyout-category')
        part_type = PartType.objects.create(name='Деталь', slug='buyout-part', category=category)
        product = Product.objects.create(
            seller=seller,
            brand=None,
            sku='BUYOUT',
            name='Товар',
            slug='buyout-product',
            category=category,
            part_type=part_type,
        )
        orders = Order.objects.bulk_create(
            [
                Order(customer=cls.user, city=city, seller=seller, status=status, delivery_method='pickup')
                for status in (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED, OrderStatusChoices.NEW)
            ]
        )
        OrderItem.objects.bulk_create(
            [
                OrderItem(
                    order=orders[index],
                    seller=seller,
                    product=product,
                    warehouse=warehouse,
                    quantity=quantity,
                    retail_price_snapshot=price,
                    discount_snapshot=discount,
                    status=status,
                )
                for index, quantity, price, discount, status in (
                    (0, 2, 100, 10, OrderItemStatusChoices.CONFIRMED),
                    (0, 1, 100, 0, OrderItemStatusChoices.REJECTED),
                    (1, 3, 50, 0, OrderItemStatusChoices.CANCELED),
                    (2, 4, 25, 0, OrderItemStatusChoices.PENDING),
                )
            ]
        )

    def test_counts_orders_units_and_discounted_amounts_in_two_queries(self):
        admin = UserAdmin(get_user_model(), AdminSite())
        with self.assertNumQueries(2):
            self.assertEqual(admin.buyout_closed_orders(self.user), '50.00%')
            self.assertEqual(admin.buyout_all_orders(self.user), '33.33%')
            self.assertEqual(admin.buyout_closed_units(self.user), '33.33%')
            self.assertEqual(admin.buyout_all_units(self.user), '20.00%')
            self.assertEqual(admin.buyout_closed_amount(self.user), '41.86%')
            self.assertEqual(admin.buyout_all_amount(self.user), '33.96%')

    def test_fields_are_read_only(self):
        admin = UserAdmin(get_user_model(), AdminSite())
        fields = {
            'buyout_closed_orders',
            'buyout_closed_units',
            'buyout_closed_amount',
            'buyout_all_orders',
            'buyout_all_units',
            'buyout_all_amount',
        }
        self.assertTrue(fields.issubset(admin.readonly_fields))

    def test_active_orders_do_not_enter_closed_denominator(self):
        Order.objects.filter(customer=self.user).update(status=OrderStatusChoices.NEW)
        admin = UserAdmin(get_user_model(), AdminSite())
        self.assertEqual(admin.buyout_closed_orders(self.user), '-')
        self.assertEqual(admin.buyout_closed_units(self.user), '-')
        self.assertEqual(admin.buyout_closed_amount(self.user), '-')
        self.assertEqual(admin.buyout_all_orders(self.user), '0.00%')
        self.assertEqual(admin.buyout_all_units(self.user), '0.00%')
        self.assertEqual(admin.buyout_all_amount(self.user), '0.00%')
