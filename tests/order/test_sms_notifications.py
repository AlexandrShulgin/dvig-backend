from unittest.mock import patch

from django.contrib.gis.geos import Point

from order.tasks import send_ready_for_pickup_sms_task
from order.models import Order, OrderStatusChoices, DeliveryTypeChoices
from pickup.models import PickupPoint
from order.services import change_order_status
from tests.order.test_app import OrderTestBase


class ReadyForPickupSMSTests(OrderTestBase):
    def setUp(self):
        self.customer = self.create_user(1)
        self.city = self.create_city()
        self.seller, _, self.store = self.create_seller_stack(self.create_user(2), self.city, 1)
        self.point = PickupPoint.objects.create(
            owner=self.customer,
            city=self.city,
            name='ПВЗ',
            slug='pvz',
            address='ул. Ленина, 1',
            location=Point(60.6, 56.8, srid=4326),
        )
        self.order = Order.objects.create(
            customer=self.customer,
            seller=self.seller,
            city=self.city,
            status=OrderStatusChoices.CONFIRMED,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=self.store,
            recipient_phone='+79991234567',
        )
        self.config = self.enterContext(patch('constance.config'))
        self.config.SMS_STORE_READY_ENABLED = True
        self.config.SMS_PICKUP_READY_ENABLED = True
        self.config.SMS_STORE_READY_TEMPLATE = 'Магазин {order_number}: {address}'
        self.config.SMS_PICKUP_READY_TEMPLATE = 'ПВЗ {order_number}: {address}'

    def test_task_sends_store_and_pickup_templates_to_recipient(self):
        self.order.status = OrderStatusChoices.READY_FOR_PICKUP
        self.order.save(update_fields=['status'])
        with patch('project.sms_backends.send_sms_message', return_value=True) as send:
            send_ready_for_pickup_sms_task(self.order.pk)
            send.assert_called_once_with(
                phone='+79991234567', text=f'Магазин {self.order.number}: {self.store.address}'
            )
            send.reset_mock()
            self.order.delivery_method = DeliveryTypeChoices.NETWORK_PICKUP_POINT
            self.order.store = None
            self.order.network_pickup_point = self.point
            self.order.save(update_fields=['delivery_method', 'store', 'network_pickup_point'])
            send_ready_for_pickup_sms_task(self.order.pk)
            send.assert_called_once_with(phone='+79991234567', text=f'ПВЗ {self.order.number}: {self.point.address}')

    def test_disabled_or_no_longer_ready_never_sends(self):
        with patch('project.sms_backends.send_sms_message') as send:
            send_ready_for_pickup_sms_task(self.order.pk)
            self.order.status = OrderStatusChoices.READY_FOR_PICKUP
            self.order.save(update_fields=['status'])
            self.config.SMS_STORE_READY_ENABLED = False
            send_ready_for_pickup_sms_task(self.order.pk)
            send.assert_not_called()

    def test_customer_phone_is_used_when_recipient_phone_missing(self):
        self.order.recipient_phone = ''
        self.order.status = OrderStatusChoices.READY_FOR_PICKUP
        self.order.save(update_fields=['recipient_phone', 'status'])
        with patch('project.sms_backends.send_sms_message', return_value=True) as send:
            send_ready_for_pickup_sms_task(self.order.pk)
        self.assertEqual(send.call_args.kwargs['phone'], str(self.customer.phone))

    def test_invalid_template_is_not_sent(self):
        self.order.status = OrderStatusChoices.READY_FOR_PICKUP
        self.order.save(update_fields=['status'])
        self.config.SMS_STORE_READY_TEMPLATE = 'Заказ {unknown}'
        with patch('project.sms_backends.send_sms_message') as send:
            send_ready_for_pickup_sms_task(self.order.pk)
        send.assert_not_called()

    def test_ready_transition_queues_only_after_commit_and_once(self):
        with patch('order.tasks.send_ready_for_pickup_sms_task.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                change_order_status(self.order, OrderStatusChoices.READY_FOR_PICKUP)
                change_order_status(self.order, OrderStatusChoices.READY_FOR_PICKUP)
                delay.assert_not_called()
            delay.assert_called_once_with(self.order.pk)
