from types import SimpleNamespace
from datetime import UTC, time, datetime, timedelta
from unittest.mock import patch

from django.utils import timezone
from django.core.exceptions import ValidationError

from core.models import CartItem
from order.tasks import expire_order_reservations_task
from seller.models import StoreWorkingHours, WarehouseWorkingHours
from order.delivery import estimate_delivery, add_working_minutes
from order.services import OrderLine, place_order
from tests.order.test_app import OrderTestBase
from core.services.shopping import ShoppingOwner, _add_cart_items
from transport_companies.common.models import DeliveryRoute, CarrierPickupPoint

from ninja.errors import HttpError


class StoreReadinessTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.seller, self.warehouse, self.store = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.product = self.create_product(self.seller)
        self.stock = self.create_stock(self.product, self.warehouse, qty=2)

    def place(self, **kwargs):
        return place_order(
            customer=self.customer,
            city=self.city,
            lines=[OrderLine(self.stock.pk, 2)],
            delivery_method='transport_company',
            transport_company_code='cdek',
            **kwargs,
        )

    def test_explicit_two_plus_three_preserves_sources_and_prices(self):
        _, warehouse, _ = self.create_seller_stack(self.create_user(3), self.city, 2)
        warehouse.seller_branch = self.warehouse.seller_branch
        warehouse.save()
        other = self.create_stock(self.product, warehouse, qty=3, price=1100)
        owner = ShoppingOwner(user=self.customer)
        _add_cart_items(owner, [(self.stock.pk, 1), (self.stock.pk, 1), (other.pk, 3)])
        self.assertEqual(list(CartItem.objects.order_by('stock_item_id').values_list('quantity', flat=True)), [2, 3])
        from seller.models import WarehouseStoreRoute

        WarehouseStoreRoute.objects.create(warehouse=other.warehouse, store=self.store, transit_minutes=60)
        order = place_order(
            customer=self.customer,
            city=self.city,
            delivery_method='pickup_point',
            store=self.store,
            lines=[OrderLine(self.stock.pk, 2), OrderLine(other.pk, 3)],
        )
        self.assertEqual(order.total_snapshot, 5300)
        self.assertEqual(order.items.count(), 2)

    def test_batch_failure_keeps_existing_cart(self):
        from django.db import transaction

        owner = ShoppingOwner(user=self.customer)
        with self.assertRaises(HttpError), transaction.atomic():
            _add_cart_items(owner, [(self.stock.pk, 1), (self.stock.pk, 2)])
        self.assertFalse(CartItem.objects.exists())

    def test_changed_price_rolls_back_reservation(self):
        with self.assertRaises(ValidationError):
            self.place(delivery_address='Улица, 1', expected_prices={self.stock.pk: 900})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)

    def test_carrier_point_and_recipient_are_snapshotted(self):
        point = CarrierPickupPoint.objects.create(
            carrier_code='cdek',
            external_code='EKB1',
            city=self.city,
            name='Пункт',
            address='Адрес',
        )
        order = self.place(carrier_pickup_point=point, recipient_name='Пётр Петров', recipient_phone='+79991234567')
        self.assertEqual(order.delivery_destination_snapshot['external_code'], 'EKB1')
        self.assertEqual(order.recipient_name, 'Пётр Петров')
        self.assertTrue(order.delivery_quote_confirmed)
        point.address = 'Другой адрес'
        point.save()
        order.refresh_from_db()
        self.assertEqual(order.delivery_destination_snapshot['address'], 'Адрес')

    def test_point_of_another_carrier_is_rejected(self):
        point = CarrierPickupPoint.objects.create(
            carrier_code='other',
            external_code='1',
            city=self.city,
            name='Пункт',
            address='Адрес',
        )
        with self.assertRaises(ValidationError):
            self.place(carrier_pickup_point=point)

    def test_destination_city_change_requires_new_quote(self):
        order = self.place(delivery_address='Адрес')
        order.delivery_quote_confirmed = True
        order.save(update_fields=['delivery_quote_confirmed'])
        order.city = self.create_city(2)
        order.save(update_fields=['city'])
        order.refresh_from_db()
        self.assertFalse(order.delivery_quote_confirmed)

    def test_paid_destination_change_is_rejected_during_form_validation(self):
        from django.forms import modelform_factory

        from payment.models import OrderPayment

        order = self.place(delivery_address='Адрес')
        OrderPayment.objects.create(order=order, provider='yookassa', amount=order.total_snapshot, status='paid')
        form_class = modelform_factory(type(order), fields=['city', 'delivery_address'])
        other_city = self.create_city(2)
        for city, address in ((self.city, 'Другой адрес'), (other_city, 'Адрес')):
            with self.subTest(city=city.pk, address=address):
                order.refresh_from_db()
                form = form_class(data={'city': city.pk, 'delivery_address': address}, instance=order)
                self.assertFalse(form.is_valid())
                self.assertIn('Нельзя менять место получения', str(form.non_field_errors()))

    def test_invalid_recipient_does_not_reserve(self):
        for phone in ('123', '', 'не телефон'):
            with self.subTest(phone=phone), self.assertRaises(ValidationError):
                self.place(delivery_address='Адрес', recipient_phone=phone)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.reserved_qty, 0)

    def test_only_online_reservation_expires(self):
        order = self.place(delivery_address='Адрес', requires_online_payment=True)
        order.reservation_expires_at = timezone.now() - timedelta(minutes=1)
        order.save(update_fields=['reservation_expires_at'])
        with patch('order.services.refund_yookassa_payments_for_canceled_order', create=True):
            expire_order_reservations_task()
        order.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(order.status, 'canceled')
        self.assertEqual(self.stock.reserved_qty, 0)

    def test_pending_payments_do_not_starve_expiry_queue(self):
        from order.models import Order
        from payment.models import OrderPayment

        older = timezone.now() - timedelta(hours=2)
        held = Order.objects.bulk_create(
            [
                Order(
                    customer=self.customer,
                    city=self.city,
                    seller=self.seller,
                    requires_online_payment=True,
                    reservation_expires_at=older,
                )
                for _ in range(100)
            ]
        )
        OrderPayment.objects.bulk_create(
            [OrderPayment(order=order, provider='yookassa', amount=1000, status='pending') for order in held]
        )
        order = self.place(delivery_address='Адрес', requires_online_payment=True)
        Order.objects.filter(pk=order.pk).update(reservation_expires_at=timezone.now() - timedelta(hours=1))
        expire_order_reservations_task()
        order.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(order.status, 'canceled')
        self.assertEqual(self.stock.reserved_qty, 0)
        self.assertEqual(Order.objects.filter(pk__in=[row.pk for row in held], status='new').count(), 100)

    def test_unknown_preparation_never_promises_immediate_delivery(self):
        result = estimate_delivery([self.stock], city=self.city, delivery_method='pickup_point', store=self.store)
        self.assertIsNone(result['estimate_max'])
        self.assertIn(f'warehouse:{self.warehouse.pk}:preparation', result['missing_reasons'])

    def configure_carrier_route(self):
        self.warehouse.preparation_minutes = 60
        self.warehouse.save()
        for day in range(1, 8):
            WarehouseWorkingHours.objects.create(
                warehouse=self.warehouse, weekday=day, opens_at=time(0), closes_at=time(23, 59)
            )
        DeliveryRoute.objects.create(
            carrier_code='cdek',
            from_city=self.city,
            to_city=self.city,
            period_min_days=1,
            period_max_days=2,
            handoff_minutes=30,
        )
        from transport_companies.cdek.models import CDEKCity

        CDEKCity.objects.create(city=self.city, cdek_code=100, cdek_name='Отправитель')

    def test_configured_carrier_route_includes_preparation_and_handoff(self):
        self.configure_carrier_route()
        now = datetime(2026, 10, 19, 8, tzinfo=UTC)
        with patch('constance.config', SimpleNamespace(CDEK_SENDER_CITY_CODE=100)):
            result = estimate_delivery(
                [self.stock], city=self.city, delivery_method='transport_company', carrier_code='cdek', now=now
            )
        self.assertEqual(datetime.fromisoformat(result['estimate_min']), now + timedelta(days=1, minutes=90))
        self.assertEqual(datetime.fromisoformat(result['estimate_max']), now + timedelta(days=2, minutes=90))

    def test_remote_sender_does_not_use_warehouse_as_carrier_origin(self):
        from transport_companies.cdek.models import CDEKCity

        self.configure_carrier_route()
        sender_city = self.create_city(2)
        CDEKCity.objects.create(city=sender_city, cdek_code=200, cdek_name='Другой отправитель')
        DeliveryRoute.objects.create(
            carrier_code='cdek',
            from_city=sender_city,
            to_city=self.city,
            period_min_days=3,
            period_max_days=4,
            handoff_minutes=30,
        )
        with patch('constance.config', SimpleNamespace(CDEK_SENDER_CITY_CODE=200)):
            result = estimate_delivery(
                [self.stock], city=self.city, delivery_method='transport_company', carrier_code='cdek'
            )
        self.assertIsNone(result['ready_at'])
        self.assertIsNone(result['estimate_max'])
        self.assertIn(f'warehouse:{self.warehouse.pk}:route', result['missing_reasons'])

    def test_unknown_sender_mapping_does_not_promise_delivery(self):
        self.configure_carrier_route()
        with patch('constance.config', SimpleNamespace(CDEK_SENDER_CITY_CODE=999)):
            result = estimate_delivery(
                [self.stock], city=self.city, delivery_method='transport_company', carrier_code='cdek'
            )
        self.assertIsNone(result['estimate_max'])
        self.assertIn('carrier:origin', result['missing_reasons'])

    def test_network_point_overrides_global_sender_and_includes_consolidation(self):
        from pickup.models import PickupPointWorkingHours
        from transport_companies.cdek.models import CDEKCity

        self.configure_carrier_route()
        sender_city = self.create_city(2)
        CDEKCity.objects.create(city=sender_city, cdek_code=200, cdek_name='Город консолидации')
        point = self.create_pickup_point(self.customer, sender_city)
        point.assembly_minutes = 30
        point.save()
        for day in range(1, 8):
            PickupPointWorkingHours.objects.create(
                pickup_point=point, weekday=day, opens_at=time(0), closes_at=time(23, 59)
            )
        DeliveryRoute.objects.create(
            carrier_code='cdek',
            from_city=sender_city,
            to_city=self.city,
            period_min_days=3,
            period_max_days=4,
            handoff_minutes=30,
        )
        now = datetime(2026, 10, 19, 8, tzinfo=UTC)
        arrival = now + timedelta(days=1)
        with (
            patch('constance.config', SimpleNamespace(CDEK_SENDER_CITY_CODE=100)),
            patch('order.delivery.scheduled_arrival', return_value=arrival) as consolidate,
        ):
            result = estimate_delivery(
                [self.stock],
                city=self.city,
                delivery_method='transport_company',
                carrier_code='cdek',
                network_pickup_point=point,
                now=now,
            )
        self.assertEqual(consolidate.call_args.args[2], now + timedelta(minutes=60))
        self.assertEqual(datetime.fromisoformat(result['ready_at']), arrival + timedelta(minutes=30))
        self.assertEqual(datetime.fromisoformat(result['estimate_min']), arrival + timedelta(days=3, minutes=60))
        self.assertEqual(datetime.fromisoformat(result['estimate_max']), arrival + timedelta(days=4, minutes=60))

    def test_working_minutes_skip_closed_day_and_holiday(self):
        hours = [
            SimpleNamespace(weekday=day, opens_at=time(9), closes_at=time(18), is_closed=False) for day in range(1, 6)
        ]
        start = datetime(2026, 10, 16, 17, 30, tzinfo=UTC)
        result = add_working_minutes(start, 60, hours=hours, tz=UTC, exceptions={'2026-10-19': None})
        self.assertEqual(result, datetime(2026, 10, 20, 9, 30, tzinfo=UTC))

    def test_store_receipt_waits_for_opening(self):
        self.warehouse.preparation_minutes = 0
        WarehouseWorkingHours.objects.create(warehouse=self.warehouse, weekday=1, opens_at=time(8), closes_at=time(18))
        StoreWorkingHours.objects.create(store=self.store, weekday=1, opens_at=time(10), closes_at=time(18))
        with patch.object(self.city, 'get_timezone', return_value=UTC):
            result = estimate_delivery(
                [self.stock],
                city=self.city,
                delivery_method='pickup_point',
                store=self.store,
                now=datetime(2026, 10, 19, 9, tzinfo=UTC),
            )
        self.assertIsNotNone(result['estimate_min'])

    def test_estimate_rejects_pickup_without_store_or_for_another_seller(self):
        from order.schemas import DeliveryEstimateInput
        from order.controllers import OrderController

        _, _, other_store = self.create_seller_stack(self.create_user(3), self.city, 2)
        for store_id in (None, other_store.pk):
            with self.subTest(store_id=store_id), self.assertRaises(HttpError):
                OrderController().delivery_estimate(
                    SimpleNamespace(),
                    DeliveryEstimateInput(
                        city_id=self.city.pk,
                        delivery_method='pickup_point',
                        store_id=store_id,
                        items=[{'stock_item_id': self.stock.pk, 'quantity': 1}],
                    ),
                )

    def test_cart_estimate_rejects_unavailable_offers(self):
        from order.schemas import DeliveryEstimateInput
        from order.controllers import OrderController

        CartItem.objects.create(user=self.customer, stock_item=self.stock, quantity=2)
        request = SimpleNamespace(user=self.customer)
        data = DeliveryEstimateInput(city_id=self.city.pk, delivery_method='pickup_point', store_id=self.store.pk)
        for changes in ({'qty': 1}, {'qty': 2, 'is_active': False}):
            with self.subTest(changes=changes):
                type(self.stock).objects.filter(pk=self.stock.pk).update(**changes)
                with self.assertRaises(HttpError) as caught:
                    OrderController().delivery_estimate(request, data)
                self.assertEqual(caught.exception.status_code, 400)
