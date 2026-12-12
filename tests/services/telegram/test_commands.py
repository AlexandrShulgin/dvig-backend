from unittest.mock import patch

from django.test import SimpleTestCase

from services.telegram import commands
from tests.order.test_app import OrderTestBase


class TelegramCommandTests(SimpleTestCase):
    @patch('services.telegram.commands.config')
    def test_admin_access_requires_user_id_and_trusted_chat(self, config):
        config.TELEGRAM_ADMIN_USER_IDS = '123, 456'
        config.TELEGRAM_MAIN_CHAT_ID = -100
        self.assertTrue(commands.is_admin(123, -100, 'supergroup'))
        self.assertTrue(commands.is_admin(123, 123, 'private'))
        self.assertFalse(commands.is_admin(789, -100, 'supergroup'))
        self.assertFalse(commands.is_admin(123, -101, 'supergroup'))
        self.assertFalse(commands.is_admin(None, -100, 'supergroup'))
        config.TELEGRAM_ADMIN_USER_IDS = ''
        self.assertFalse(commands.is_admin(123, -100, 'supergroup'))

    def test_order_rejects_invalid_numbers_without_query(self):
        for number in ('', '-1', '１２３', '1 2', '0', '9' * 20, '9223372036854775808'):
            with self.subTest(number=number):
                self.assertIn('Использование', commands.order_details(number))

    @patch('order.models.Order.objects')
    def test_order_not_found(self, orders):
        orders.select_related.return_value.filter.return_value.first.return_value = None
        self.assertEqual(commands.order_details('123'), 'Заказ не найден')
        orders.select_related.return_value.filter.assert_called_once_with(number=123)

    @patch('project.celery.app')
    @patch('core.views._check_redis')
    @patch('core.views._check_database')
    def test_health_reports_unavailable_without_exception_details(self, database, redis, app):
        database.side_effect = RuntimeError('secret')
        redis.return_value = None
        app.control.inspect.return_value.ping.return_value = {'worker': {'ok': 'pong'}}
        result = commands.health()
        self.assertIn('PostgreSQL: недоступен', result)
        self.assertIn('Redis: работает', result)
        self.assertIn('Celery: воркеров отвечает 1', result)
        self.assertNotIn('secret', result)

    @patch('project.celery.app')
    def test_queue_separates_broker_and_worker_counts(self, app):
        app.amqp.queues = {'celery': object()}
        connection = app.connection_for_read.return_value.__enter__.return_value
        queue = connection.SimpleQueue.return_value
        queue.qsize.return_value = 3
        inspector = app.control.inspect.return_value
        inspector.active.return_value = {'worker': [1, 2]}
        inspector.reserved.return_value = {'worker': [1]}
        result = commands.queue_status()
        self.assertIn('celery: ожидает 3', result)
        self.assertIn('Выполняется: 2', result)
        self.assertIn('Зарезервировано воркерами: 1', result)
        queue.close.assert_called_once()

    @patch('project.celery.app')
    def test_missing_broker_queue_counts_as_empty(self, app):
        from kombu.exceptions import ChannelError

        app.amqp.queues = {'celery': object()}
        connection = app.connection_for_read.return_value.__enter__.return_value
        connection.SimpleQueue.return_value.qsize.side_effect = ChannelError(reply_text='not found', reply_code='404')
        inspector = app.control.inspect.return_value
        inspector.active.return_value = {}
        inspector.reserved.return_value = {}
        result = commands.queue_status()
        self.assertIn('celery: ожидает 0', result)
        self.assertNotIn('Брокер недоступен', result)

    @patch('project.celery.app')
    def test_queue_reports_errors_without_exception_details(self, app):
        app.connection_for_read.side_effect = RuntimeError('secret')
        app.control.inspect.return_value.active.return_value = None
        result = commands.queue_status()
        self.assertIn('Брокер недоступен', result)
        self.assertIn('Воркеры не ответили', result)
        self.assertNotIn('secret', result)


class TelegramOrderTests(OrderTestBase):
    def test_order_details_use_public_number_and_include_items(self):
        from order.models import Order, OrderItem, DeliveryTypeChoices

        owner = self.create_user(1)
        customer = self.create_user(2)
        city = self.create_city()
        seller, warehouse, store = self.create_seller_stack(owner, city, index=1)
        product = self.create_product(seller)
        order = Order.objects.create(
            customer=customer,
            city=city,
            seller=seller,
            number=12345678,
            delivery_method=DeliveryTypeChoices.PICKUP_POINT,
            store=store,
            total_snapshot=2000,
        )
        OrderItem.objects.create(
            order=order,
            seller=seller,
            warehouse=warehouse,
            product=product,
            quantity=2,
            retail_price_snapshot=1000,
        )
        result = commands.order_details(str(order.number))
        self.assertIn('Заказ №12345678', result)
        self.assertIn(product.name, result)
        self.assertIn('2000 ₽', result)
        self.assertIn(f'/admin/order/order/{order.pk}/change/', result)
        self.assertNotIn(str(customer.phone), result)
