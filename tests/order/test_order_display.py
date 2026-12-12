from django.test import RequestFactory, SimpleTestCase
from django.contrib import admin
from django.contrib.auth import get_user_model

from geo.models import City
from order.models import Order, DeliveryTypeChoices
from payment.models import OrderPayment
from tests.order.test_app import OrderTestBase


class OrderDisplayTests(SimpleTestCase):
    def make_order(self, **kwargs):
        return Order(
            number=123456789,
            city=City(pk=1, name='Екатеринбург', name_loct='в Екатеринбурге'),
            customer=get_user_model()(pk=1, first_name='Иван', middle_name='Иванович', last_name='Иванов'),
            recipient_name='Другой получатель',
            **kwargs,
        )

    def test_carrier_order_shows_city_buyer_short_name_and_carrier(self):
        for carrier, name in (('cdek', 'СДЭК'), ('dellin', 'Деловые Линии')):
            with self.subTest(carrier=carrier):
                order = self.make_order(
                    delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY, transport_company_code=carrier
                )
                self.assertEqual(str(order), f'Заказ №123456789 в Екатеринбурге для Иван И. через {name}')

    def test_other_delivery_methods_are_distinguishable(self):
        for method, label in (
            (DeliveryTypeChoices.PICKUP_POINT, 'Самовывоз'),
            (DeliveryTypeChoices.NETWORK_PICKUP_POINT, 'Сетевой ПВЗ'),
            (DeliveryTypeChoices.CITY_COURIER, 'Курьером по городу'),
            (DeliveryTypeChoices.TRANSPORT_COMPANY, 'Транспортная компания'),
        ):
            with self.subTest(method=method):
                self.assertEqual(
                    str(self.make_order(delivery_method=method)),
                    f'Заказ №123456789 в Екатеринбурге для Иван И. - {label}',
                )

    def test_city_courier_preserves_carrier_name(self):
        order = self.make_order(delivery_method=DeliveryTypeChoices.CITY_COURIER, transport_company_code='cdek')
        self.assertTrue(str(order).endswith('- Курьером по городу (СДЭК)'))

    def test_incomplete_customer_city_and_delivery_are_safe(self):
        order = self.make_order()
        order.city.name_loct = None
        order.customer.first_name = ''
        self.assertEqual(str(order), 'Заказ №123456789 г. Екатеринбург для Иванов')
        order.customer.last_name = ''
        order.customer.username = 'buyer'
        self.assertTrue(str(order).endswith('для buyer'))
        order.customer.username = ''
        self.assertTrue(str(order).endswith('для покупателя #1'))
        self.assertEqual(str(Order(number=None)), 'Новый заказ')

    def test_missing_middle_name_and_unknown_carrier_are_supported(self):
        order = self.make_order(delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY, transport_company_code='future')
        order.customer.middle_name = None
        self.assertEqual(str(order), 'Заказ №123456789 в Екатеринбурге для Иван И. через future')


class OrderDisplayQueryTests(OrderTestBase):
    def test_admin_order_labels_do_not_fetch_city_and_customer_per_row(self):
        user = self.create_user(1)
        user.is_staff = user.is_superuser = True
        user.save()
        city = self.create_city()
        seller, _, store = self.create_seller_stack(user, city, 1)
        order = Order.objects.create(
            customer=user, city=city, seller=seller, store=store, delivery_method=DeliveryTypeChoices.PICKUP_POINT
        )
        OrderPayment.objects.create(order=order, amount=1000)
        request = RequestFactory().get('/admin/')
        request.user = user
        orders = list(admin.site._registry[Order].get_queryset(request))
        payment_admin = admin.site._registry[OrderPayment]
        payments = list(payment_admin.get_queryset(request).select_related(*payment_admin.list_select_related))

        with self.assertNumQueries(0):
            self.assertIn('Иван И.', str(orders[0]))
            self.assertIn('Иван И.', str(payments[0].order))
