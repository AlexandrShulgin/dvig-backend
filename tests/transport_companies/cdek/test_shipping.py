from types import SimpleNamespace
from decimal import Decimal
from contextlib import nullcontext
from unittest.mock import patch

from django.test import SimpleTestCase

from order.models import Order, OrderCargoPlace
from order.services import OrderLine, place_order, cancel_order, OrderTransitionError
from tests.order.test_app import OrderTestBase
from transport_companies.cdek.services import create_cdek_order, _create_cdek_order
from transport_companies.common.models import CarrierPickupPoint
from transport_companies.cdek.exceptions import CDEKError


class CDEKShippingTests(OrderTestBase):
    def setUp(self):
        customer = self.create_user(1)
        city = self.create_city()
        seller, warehouse, _ = self.create_seller_stack(self.create_user(2), city, 1)
        stock = self.create_stock(self.create_product(seller), warehouse)
        self.stock = stock
        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek', external_code='EKB1', city=city, name='Пункт', address='Адрес', weight_max=30
        )
        order = place_order(
            customer=customer,
            city=city,
            delivery_method='transport_company',
            transport_company_code='cdek',
            carrier_pickup_point=point,
            lines=[OrderLine(stock.pk, 1)],
            recipient_name='Пётр',
            recipient_phone='+79991234567',
        )
        order.tariff_code = 136
        order.delivery_quote_confirmed = True
        order.status = 'ready_to_ship'
        order.save()
        OrderCargoPlace.objects.create(
            order=order, number=1, length_cm=50, width_cm=40, height_cm=30, weight_kg=Decimal('7.25')
        )
        self.order = order
        self.config = SimpleNamespace(
            CDEK_SENDER_NAME='ДВИГ', CDEK_SENDER_PHONE='+79991234568', CDEK_SENDER_ADDRESS='Отправитель'
        )

    def test_destination_recipient_and_real_packages_are_sent(self):
        order = self.order
        with (
            patch('constance.config', self.config),
            patch('transport_companies.cdek.services.get_cdek_client') as client,
            patch('transport_companies.cdek.services._get_sender_city_code', return_value=1),
            patch('transport_companies.cdek.services._get_recipient_city_code', return_value=2),
        ):
            client.return_value.order.create.return_value.get_entry_uuid.return_value = 'uuid-1'
            client.return_value.order.get_by_uuid.return_value.entity.cdek_number = 12345
            tracking = _create_cdek_order(order)
        request = client.return_value.order.create.call_args.args[0]
        self.assertEqual(request.delivery_point, 'EKB1')
        self.assertIsNone(request.to_location)
        self.assertEqual(request.recipient.name, 'Пётр')
        self.assertEqual(request.packages[0].weight, 7250)
        self.assertEqual(request.packages[0].length, 50)
        self.assertEqual(tracking, '12345')
        order.refresh_from_db()
        self.assertEqual(order.carrier_order_uuid, 'uuid-1')

    def test_cancellation_during_request_preparation_prevents_provider_call(self):
        with (
            patch('constance.config', self.config),
            patch('transport_companies.cdek.services.get_cdek_client') as client,
            patch('transport_companies.cdek.services._get_sender_city_code', return_value=1),
            patch('transport_companies.cdek.services._get_recipient_city_code', return_value=2),
        ):

            def cancel_before_claim():
                cancel_order(self.order)
                return client.return_value

            client.side_effect = cancel_before_claim
            with self.assertRaisesMessage(CDEKError, 'Заказ не готов к отправке'):
                _create_cdek_order(self.order)
        client.return_value.order.create.assert_not_called()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'canceled')
        self.assertIsNone(self.order.carrier_request_started_at)

    def test_started_shipment_blocks_cancellation_and_preserves_reservation(self):
        from django.utils import timezone

        Order.objects.filter(pk=self.order.pk).update(carrier_request_started_at=timezone.now())
        with self.assertRaisesMessage(OrderTransitionError, 'Сначала сверьте'):
            cancel_order(self.order)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'ready_to_ship')
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 1)


class CDEKRetryTests(SimpleTestCase):
    def test_canceled_order_does_not_create_shipment(self):
        order = SimpleNamespace(
            pk=1, status='canceled', tracking_number='', carrier_order_uuid='', carrier_request_started_at=None
        )
        with (
            patch('django.db.connection', SimpleNamespace(in_atomic_block=False)),
            patch('common.locks.redis_lock', return_value=nullcontext()),
            patch('order.models.Order.objects.get', return_value=order),
            patch('transport_companies.cdek.services._create_cdek_order') as create,
        ):
            with self.assertRaisesMessage(CDEKError, 'Заказ не готов к отправке'):
                create_cdek_order(order)
        create.assert_not_called()

    def test_tariffs_use_mapped_city_codes_and_explicit_weight(self):
        from transport_companies.cdek.controllers import CDEKController

        def mapped_city(city_id, **kwargs):
            return SimpleNamespace(values_list=lambda *args, **kwargs: [city_id * 10])

        with (
            patch('transport_companies.cdek.models.CDEKCity.objects.filter', side_effect=mapped_city),
            patch(
                'transport_companies.cdek.services.calculate_cdek_delivery', autospec=True, return_value=[]
            ) as calculate,
        ):
            self.assertEqual(CDEKController().get_tariffs(from_city_id=1, to_city_id=2, weight_grams=7250), [])
        calculate.assert_called_once_with(from_cdek_code=10, to_cdek_code=20, weight_grams=7250)

    def test_unknown_previous_result_blocks_second_shipment(self):
        order = SimpleNamespace(pk=1, tracking_number='', carrier_order_uuid='', carrier_request_started_at=True)
        with (
            patch('django.db.connection', SimpleNamespace(in_atomic_block=False)),
            patch('common.locks.redis_lock', return_value=nullcontext()),
            patch('order.models.Order.objects.get', return_value=order),
            patch('transport_companies.cdek.services._create_cdek_order') as create,
        ):
            with self.assertRaises(CDEKError):
                create_cdek_order(order)
        create.assert_not_called()
