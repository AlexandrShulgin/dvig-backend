"""Тесты сервисного слоя и WebSocket consumer для чатов."""

import json

from io import BytesIO
from datetime import timedelta
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.contrib.auth.models import Permission
from django.db.migrations.executor import MigrationExecutor
from django.core.files.uploadedfile import SimpleUploadedFile

from PIL import Image
from constance.test import override_config

from chat import services
from geo.models import City, Region, Country, District
from chat.models import (
    ChatRoom,
    ChatMessage,
    ChatRoomPin,
    ChatAttachment,
    ChatSupportRequest,
    ChatRoomTypeChoices,
    ChatRoomStatusChoices,
    ChatAttachmentTypeChoices,
    ChatSupportRequestStatusChoices,
)
from seller.models import Seller, Warehouse, SellerBranch, SellerMembership
from chat.serialization import serialize_message


User = get_user_model()


def image_upload(name='photo.jpg', image_format='JPEG', *, animated=False):
    buffer = BytesIO()
    image = Image.new('RGB', (32, 24), 'red')
    options = {'save_all': True, 'append_images': [Image.new('RGB', (32, 24), 'blue')]} if animated else {}
    image.save(buffer, format=image_format, **options)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=f'image/{image_format.lower()}')


def make_message(*, room, sender=None, **kwargs):
    with transaction.atomic():
        room = services._lock_room(room)
        return services._create_message(room=room, sender=sender, **kwargs)


class AttachmentTypeTests(TestCase):
    def test_audio_detected_by_mime_or_extension(self):
        self.assertEqual(ChatAttachment.detect_type('voice.webm', 'audio/webm'), ChatAttachmentTypeChoices.AUDIO)
        self.assertEqual(ChatAttachment.detect_type('voice.mp3'), ChatAttachmentTypeChoices.AUDIO)

    @override_config(
        CHAT_ATTACHMENT_IMAGE_EXTENSIONS='png',
        CHAT_ATTACHMENT_FILE_EXTENSIONS='txt',
        CHAT_ATTACHMENT_AUDIO_EXTENSIONS='mp3',
        CHAT_ATTACHMENT_VIDEO_EXTENSIONS='mp4',
    )
    def test_attachment_formats_change_without_restart(self):
        allowed = SimpleUploadedFile('notes.txt', b'notes', content_type='text/plain')
        rejected = SimpleUploadedFile('document.pdf', b'pdf', content_type='application/pdf')

        self.assertEqual(
            services._attachment_data(file=allowed, original_name=allowed.name, mime_type='text/plain')[0], 'file'
        )
        with self.assertRaisesMessage(ValueError, 'Тип файла .pdf не поддерживается'):
            services._attachment_data(file=rejected, original_name=rejected.name, mime_type='application/pdf')

    @override_config(CHAT_ATTACHMENT_FILE_MAX_MB=1)
    def test_attachment_size_changes_without_restart(self):
        file = SimpleUploadedFile('notes.txt', b'x' * (1024 * 1024 + 1), content_type='text/plain')

        with self.assertRaisesMessage(ValueError, 'лимит 1 МБ'):
            services._attachment_data(file=file, original_name=file.name, mime_type=file.content_type)


class ChatTestBase(TestCase):
    """Базовая фикстура для тестов чата."""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='chat-owner',
            email='chat-owner@example.com',
            phone='+79990000001',
        )
        self.customer = User.objects.create_user(
            username='chat-customer',
            email='chat-customer@example.com',
            phone='+79990000002',
        )
        self.other_user = User.objects.create_user(
            username='chat-other',
            email='chat-other@example.com',
            phone='+79990000003',
        )

        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Центральный')
        region, _ = Region.objects.get_or_create(
            country=country,
            district=district,
            name='Московская область',
            iso_code='RU-MO',
        )
        city, _ = City.objects.get_or_create(
            region=region, name='Москва', defaults={'location': Point(37.6173, 55.7558)}
        )

        self.seller = Seller.objects.create(
            owner=self.owner,
            name='Тест Продавец',
            slug='test-seller',
            inn='7707083893',
            kpp='770701001',
            ogrn='1027700132195',
        )
        SellerBranch.objects.create(seller=self.seller, city=city)

    def make_room(self, **kwargs) -> ChatRoom:
        defaults = {
            'customer': self.customer,
            'seller': self.seller,
            'room_type': ChatRoomTypeChoices.SELLER_CUSTOMER,
            'status': ChatRoomStatusChoices.OPEN,
        }
        defaults.update(kwargs)
        return ChatRoom.objects.create(**defaults)

    def request_support(self, *, room: ChatRoom, requested_by=None):
        """Создаёт обращение без внешней доставки уведомления"""

        with patch('chat.services._notify_support_staff_new_request'):
            return services.request_support(room=room, requested_by=requested_by or self.customer)


# ---------------------------------------------------------------------------
# Тесты: get_or_create_room
# ---------------------------------------------------------------------------


class GetOrCreateRoomTests(ChatTestBase):
    def test_creates_new_room(self):
        room, created = services.get_or_create_room(customer=self.customer, seller=self.seller)
        self.assertTrue(created)
        self.assertEqual(room.customer, self.customer)
        self.assertEqual(room.seller_id, self.seller.pk)
        self.assertEqual(room.status, ChatRoomStatusChoices.OPEN)
        self.assertGreaterEqual(room.pk, 100_000_000)
        self.assertLessEqual(room.pk, 999_999_999)

    def test_returns_existing_open_room(self):
        room1, _ = services.get_or_create_room(customer=self.customer, seller=self.seller)
        room2, created = services.get_or_create_room(customer=self.customer, seller=self.seller)
        self.assertFalse(created)
        self.assertEqual(room1.pk, room2.pk)

    def test_room_retries_random_id_collision(self):
        first = self.make_room(id=123_456_789)

        with patch('common.models.generate_random_id', return_value=987_654_321):
            second = self.make_room(id=first.pk, customer=self.other_user)

        self.assertEqual(second.pk, 987_654_321)
        self.assertEqual(ChatRoom.objects.count(), 2)

    def test_support_room_has_no_seller(self):
        """support-комната создаётся без seller."""
        from chat.models import ChatRoomTypeChoices

        room, created = services.get_or_create_room(
            customer=self.customer,
            room_type=ChatRoomTypeChoices.SUPPORT,
        )
        self.assertTrue(created)
        self.assertIsNone(room.seller_id)

    @override_config(CHAT_DAILY_CREATED_ROOMS_LIMIT=2)
    def test_daily_limit_allows_existing_room_but_blocks_new_room(self):
        """После исчерпания лимита можно открыть существующую, но нельзя создать новую"""

        for _ in range(1):
            self.make_room(status=ChatRoomStatusChoices.CLOSED)
        existing = self.make_room(room_type=ChatRoomTypeChoices.SUPPORT, seller=None)

        room, created = services.get_or_create_room(
            customer=self.customer,
            room_type=ChatRoomTypeChoices.SUPPORT,
        )

        self.assertFalse(created)
        self.assertEqual(room, existing)
        with self.assertRaisesMessage(services.ChatRoomDailyLimitError, 'не более 2 чатов в день'):
            services.get_or_create_room(customer=self.customer, room_type=ChatRoomTypeChoices.AI)

    @override_config(CHAT_DAILY_CREATED_ROOMS_LIMIT=2)
    def test_create_room_limit_returns_unified_api_error(self):
        for _ in range(2):
            self.make_room(status=ChatRoomStatusChoices.CLOSED)

        self.client.force_login(self.customer)
        response = self.client.post(
            '/api/chat/rooms',
            data=json.dumps({'room_type': ChatRoomTypeChoices.SUPPORT}),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(response.status_code, 429)
        payload = response.json()
        self.assertEqual(payload['error']['code'], 'chat_daily_limit_exceeded')
        self.assertEqual(payload['error']['details'], {'limit': 2})
        self.assertIn('не более 2 чатов в день', payload['error']['message'])
        self.assertIn('request_id', payload)

    @override_config(CHAT_DAILY_CREATED_ROOMS_LIMIT=2)
    def test_daily_room_limit_resets_at_start_of_new_day(self):
        for _ in range(2):
            self.make_room(status=ChatRoomStatusChoices.CLOSED)
        ChatRoom.objects.filter(customer=self.customer).update(created_at=timezone.now() - timedelta(days=1))

        room, created = services.get_or_create_room(
            customer=self.customer,
            room_type=ChatRoomTypeChoices.SUPPORT,
        )

        self.assertTrue(created)
        self.assertEqual(room.customer, self.customer)

    def test_chat_http_and_validation_errors_use_unified_contract(self):
        self.client.force_login(self.customer)

        bad_request = self.client.post(
            '/api/chat/rooms',
            data=json.dumps({}),
            content_type='application/json',
            secure=True,
        )
        validation_error = self.client.put(
            '/api/chat/rooms/pins',
            data=json.dumps({'room_ids': 'not-a-list'}),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(bad_request.status_code, 400)
        self.assertEqual(bad_request.json()['error']['code'], 'bad_request')
        self.assertEqual(validation_error.status_code, 422)
        self.assertEqual(validation_error.json()['error']['code'], 'validation_error')
        self.assertIsInstance(validation_error.json()['error']['details'], list)

    def test_chat_authentication_error_uses_unified_contract(self):
        response = self.client.get('/api/chat/rooms', secure=True)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error']['code'], 'authentication_required')

    def test_creates_separate_rooms_by_order(self):
        """Диалог без заказа имеет order=None."""
        room_general, _ = services.get_or_create_room(customer=self.customer, seller=self.seller)
        self.assertIsNone(room_general.order_id)


class RoomProductOrderTests(ChatTestBase):
    """Создание комнаты по товару/заказу: вывод продавца и проверка владения"""

    def _create_product(self):
        from catalog.models import Brand, Product, Category, PartType

        brand = Brand.objects.create(name='Chat brand', slug='chat-brand')
        category = Category.add_root(name='Chat category', slug='chat-category')
        part_type = PartType.objects.create(category=category, name='Chat part', slug='chat-part')
        return Product.objects.create(
            seller=self.seller,
            brand=brand,
            category=category,
            part_type=part_type,
            sku='CHAT-SKU-1',
            oem='CHAT-OEM',
            oem_codes=['CHAT-OEM', 'CHAT-OEM-2'],
            name='Chat product',
            slug='chat-product',
        )

    def _create_order(self, customer):
        from order.models import Order, DeliveryTypeChoices

        city = City.objects.get(name='Москва')
        return Order.objects.create(
            customer=customer,
            city=city,
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )

    def test_room_by_product_derives_seller(self):
        """По product_id продавец берётся из товара, отдельный seller_id не нужен."""

        product = self._create_product()
        room, created = services.get_or_create_room(customer=self.customer, product_id=product.pk)

        self.assertTrue(created)
        self.assertEqual(room.seller_id, self.seller.pk)
        self.assertEqual(room.product_id, product.pk)

    def test_room_by_product_with_conflicting_seller_raises(self):
        """Несовпадение product.seller и переданного seller_id отклоняется."""

        product = self._create_product()
        other_seller = Seller.objects.create(
            owner=self.owner,
            name='Other seller',
            slug='other-seller',
            inn='7707083894',
            kpp='770701002',
            ogrn='1027700132196',
        )

        with self.assertRaises(ValueError):
            services.get_or_create_room(customer=self.customer, product_id=product.pk, seller_id=other_seller.pk)

    def test_room_by_foreign_order_denied(self):
        """Нельзя открыть комнату по чужому заказу."""

        order = self._create_order(customer=self.other_user)

        with self.assertRaises(PermissionError):
            services.get_or_create_room(customer=self.customer, order_id=order.pk)

    def test_room_by_own_order_uses_order_seller(self):
        """По своему заказу продавец берётся из заказа."""

        order = self._create_order(customer=self.customer)
        room, created = services.get_or_create_room(customer=self.customer, order_id=order.pk)

        self.assertTrue(created)
        self.assertEqual(room.order_id, order.pk)
        self.assertEqual(room.seller_id, self.seller.pk)

    def test_room_list_includes_product_last_message_and_attachment_url(self):
        """Список комнат отдаёт данные для превью без дополнительных API-запросов"""

        from catalog.models import Picture

        product = self._create_product()
        branch = self.seller.branches.get()
        warehouse = Warehouse.objects.create(
            city=branch.city,
            name='Chat warehouse',
            organization_name=self.seller.name,
            organization_inn=self.seller.inn,
            seller_branch=branch,
            address='Москва',
            location=Point(37.6173, 55.7558),
        )
        from catalog.models import Product, ProductStock

        ProductStock.objects.create(
            product=product,
            warehouse=warehouse,
            qty=1,
            price=12_345,
            wholesale_price=10_000,
        )
        Product.objects.filter(pk=product.pk).update(min_price=12_345, in_stock=True)
        product.refresh_from_db()
        self.assertEqual(product.min_price, 12_345)
        Picture.objects.create(product=product, source='rossko', image='catalog/chat-product.jpg')
        room = self.make_room(product=product)
        message = services.send_message(room=room, sender=self.customer, text='Последнее сообщение')
        ChatAttachment.objects.create(
            message=message,
            attachment_type='image',
            file='chat/attachments/test.png',
            original_name='test.png',
            file_size=123,
            mime_type='image/png',
        )

        self.client.force_login(self.customer)
        response = self.client.get('/api/chat/rooms', secure=True)

        self.assertEqual(response.status_code, 200)
        data = response.json()[0]
        self.assertEqual(data['product']['sku'], product.sku)
        self.assertEqual(data['product']['oem'], 'CHAT-OEM')
        self.assertEqual(data['product']['oem_codes'], ['CHAT-OEM', 'CHAT-OEM-2'])
        self.assertEqual(data['product']['price'], 12_345)
        self.assertEqual(data['product']['seller']['id'], self.seller.pk)
        self.assertEqual(data['product']['seller']['name'], self.seller.name)
        self.assertTrue(data['product']['images'][0].endswith('catalog/chat-product.jpg'))
        self.assertEqual(data['last_message']['text'], 'Последнее сообщение')
        self.assertIn('chat/attachments/test.png', data['last_message']['attachments'][0]['url'])

        ProductStock.objects.filter(product=product).update(qty=0)
        product.refresh_from_db()
        self.assertIsNone(product.min_price)
        response = self.client.get('/api/chat/rooms', secure=True)
        self.assertEqual(response.json()[0]['product']['price'], 12_345)


class ChatRoomSearchFilterTests(ChatTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.customer)

    def test_searches_message_text_without_exposing_foreign_rooms(self):
        matching = self.make_room()
        self.make_room()
        foreign = self.make_room(customer=self.other_user)
        make_message(room=matching, sender=self.owner, text='unique brake pads')
        make_message(room=foreign, sender=self.owner, text='unique brake pads')

        response = self.client.get('/api/chat/rooms', {'q': 'brake pads'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [matching.pk])

    def test_filters_order_rooms(self):
        from order.models import Order, DeliveryTypeChoices

        order = Order.objects.create(
            customer=self.customer,
            city=City.objects.get(name='Москва'),
            seller=self.seller,
            delivery_method=DeliveryTypeChoices.TRANSPORT_COMPANY,
        )
        order_room = self.make_room(order=order)
        self.make_room()

        response = self.client.get('/api/chat/rooms', {'room_filter': 'orders'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [order_room.pk])

    def test_filters_unread_rooms_for_current_user(self):
        unread = self.make_room()
        own_message = self.make_room()
        make_message(room=unread, sender=self.owner, text='Ответ')
        make_message(room=own_message, sender=self.customer, text='Мой вопрос')

        response = self.client.get('/api/chat/rooms', {'room_filter': 'unread'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [unread.pk])

    def test_rejects_oversized_search_query(self):
        response = self.client.get('/api/chat/rooms', {'q': 'x' * 101}, secure=True)

        self.assertEqual(response.status_code, 400)


# ---------------------------------------------------------------------------
# Тесты: закреплённые комнаты
# ---------------------------------------------------------------------------


class ChatRoomPinTests(ChatTestBase):
    def make_rooms(self, count: int) -> list[ChatRoom]:
        return [self.make_room() for _ in range(count)]

    def put_pins(self, room_ids: list[int]):
        return self.client.put(
            '/api/chat/rooms/pins',
            data=json.dumps({'room_ids': room_ids}),
            content_type='application/json',
            secure=True,
        )

    def test_accepts_ten_rooms_and_preserves_order(self):
        rooms = self.make_rooms(10)

        pins = services.set_room_pins(user=self.customer, room_ids=[room.pk for room in reversed(rooms)])

        self.assertEqual([pin.room_id for pin in pins], [room.pk for room in reversed(rooms)])
        self.assertEqual([pin.sort_order for pin in pins], list(range(10)))

    @override_config(CHAT_PINNED_ROOMS_LIMIT=1)
    def test_rejects_more_than_configured_rooms_without_changing_existing_pins(self):
        rooms = self.make_rooms(2)
        services.set_room_pins(user=self.customer, room_ids=[rooms[0].pk])

        with self.assertRaisesMessage(ValueError, 'не более 1'):
            services.set_room_pins(user=self.customer, room_ids=[room.pk for room in rooms])

        self.assertEqual(
            list(ChatRoomPin.objects.filter(user=self.customer, is_active=True).values_list('room_id', flat=True)),
            [rooms[0].pk],
        )

    def test_rejects_duplicate_room_ids(self):
        room = self.make_room()

        with self.assertRaisesMessage(ValueError, 'дубликаты'):
            services.set_room_pins(user=self.customer, room_ids=[room.pk, room.pk])

    def test_rejects_missing_and_inaccessible_rooms(self):
        foreign_room = self.make_room(customer=self.other_user)

        for room_id in (foreign_room.pk, 999_999_999):
            with self.subTest(room_id=room_id), self.assertRaises(PermissionError):
                services.set_room_pins(user=self.customer, room_ids=[room_id])

    def test_reorder_reuses_pins_and_deactivates_removed_room(self):
        first, second, third = self.make_rooms(3)
        services.set_room_pins(user=self.customer, room_ids=[first.pk, second.pk, third.pk])

        pins = services.set_room_pins(user=self.customer, room_ids=[third.pk, first.pk])

        self.assertEqual([(pin.room_id, pin.sort_order) for pin in pins], [(third.pk, 0), (first.pk, 1)])
        removed = ChatRoomPin.objects.get(user=self.customer, room=second)
        self.assertFalse(removed.is_active)

    def test_empty_list_unpins_every_room(self):
        room = self.make_room()
        services.set_room_pins(user=self.customer, room_ids=[room.pk])

        self.assertEqual(services.set_room_pins(user=self.customer, room_ids=[]), [])
        self.assertFalse(ChatRoomPin.objects.get(user=self.customer, room=room).is_active)

    @override_config(CHAT_PINNED_ROOMS_LIMIT=11)
    def test_runtime_limit_can_exceed_previous_fixed_limit(self):
        rooms = self.make_rooms(11)

        pins = services.set_room_pins(user=self.customer, room_ids=[room.pk for room in rooms])

        self.assertEqual(pins[-1].sort_order, 10)

    def test_api_replaces_pins_and_returns_positions(self):
        first, second = self.make_rooms(2)
        self.client.force_login(self.customer)

        response = self.put_pins([second.pk, first.pk])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {'room_id': second.pk, 'sort_order': 0},
                {'room_id': first.pk, 'sort_order': 1},
            ],
        )

    def test_api_rejects_inaccessible_room(self):
        room = self.make_room(customer=self.other_user)
        self.client.force_login(self.customer)

        response = self.put_pins([room.pk])

        self.assertEqual(response.status_code, 403)
        self.assertEqual(ChatRoomPin.objects.count(), 0)

    def test_room_list_orders_personal_pins_before_recent_rooms(self):
        first, second, third = self.make_rooms(3)
        now = timezone.now()
        ChatRoom.objects.filter(pk=first.pk).update(last_message_at=now)
        ChatRoom.objects.filter(pk=second.pk).update(last_message_at=now - timedelta(minutes=1))
        ChatRoom.objects.filter(pk=third.pk).update(last_message_at=now - timedelta(minutes=2))
        services.set_room_pins(user=self.owner, room_ids=[first.pk])
        services.set_room_pins(user=self.customer, room_ids=[third.pk, second.pk])
        self.client.force_login(self.customer)

        response = self.client.get('/api/chat/rooms', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [third.pk, second.pk, first.pk])
        self.assertEqual([item['pin_position'] for item in response.json()], [0, 1, None])


# ---------------------------------------------------------------------------
# Тесты: обращения поддержки в обычном диалоге
# ---------------------------------------------------------------------------


class ChatSupportRequestTests(ChatTestBase):
    def setUp(self):
        super().setUp()
        self.support = User.objects.create_user(
            username='chat-support-agent',
            email='chat-support-agent@example.com',
            phone='+79990000030',
            first_name='Анна',
            last_name='Поддержка',
            is_staff=True,
        )
        self.other_support = User.objects.create_user(
            username='chat-support-other',
            email='chat-support-other@example.com',
            phone='+79990000031',
            is_staff=True,
        )

    def test_customer_and_seller_can_request_support(self):
        customer_room = self.make_room()
        seller_room = self.make_room(customer=self.other_user)

        customer_request, customer_created = self.request_support(room=customer_room)
        seller_request, seller_created = self.request_support(room=seller_room, requested_by=self.owner)

        self.assertTrue(customer_created)
        self.assertTrue(seller_created)
        self.assertEqual(customer_request.requested_by, self.customer)
        self.assertEqual(seller_request.requested_by, self.owner)

    def test_outsider_and_non_seller_room_cannot_request_support(self):
        room = self.make_room()
        support_room = self.make_room(seller=None, room_type=ChatRoomTypeChoices.SUPPORT)

        with self.assertRaises(PermissionError):
            self.request_support(room=room, requested_by=self.other_user)
        with self.assertRaises(ValueError):
            self.request_support(room=support_room)

    def test_repeated_request_is_idempotent_and_closed_request_can_be_reopened(self):
        room = self.make_room()

        first, created = self.request_support(room=room)
        repeated, repeated_created = self.request_support(room=room, requested_by=self.owner)
        services.take_support_request(room=room, assignee=self.support)
        services.close_support_request(room=room, closed_by=self.support)
        reopened, reopened_created = self.request_support(room=room, requested_by=self.owner)

        self.assertTrue(created)
        self.assertFalse(repeated_created)
        self.assertEqual(repeated.pk, first.pk)
        self.assertTrue(reopened_created)
        self.assertNotEqual(reopened.pk, first.pk)
        self.assertEqual(ChatSupportRequest.objects.filter(room=room).count(), 2)

    def test_only_one_support_employee_can_take_request(self):
        room = self.make_room()
        support_request, _ = self.request_support(room=room)

        with self.assertRaises(PermissionError):
            services.take_support_request(room=room, assignee=self.owner)

        taken, created = services.take_support_request(room=room, assignee=self.support)
        repeated, repeated_created = services.take_support_request(room=room, assignee=self.support)

        self.assertTrue(created)
        self.assertFalse(repeated_created)
        self.assertEqual(taken.pk, repeated.pk)
        self.assertEqual(taken.assignee, self.support)
        self.assertIsNotNone(taken.taken_at)
        with self.assertRaises(PermissionError):
            services.take_support_request(room=room, assignee=self.other_support)

        support_request.refresh_from_db()
        self.assertEqual(support_request.assignee, self.support)

    def test_only_assignee_or_superuser_can_close_request(self):
        room = self.make_room()
        self.request_support(room=room)
        services.take_support_request(room=room, assignee=self.support)

        with self.assertRaises(PermissionError):
            services.close_support_request(room=room, closed_by=self.other_support)

        closed, _ = services.close_support_request(room=room, closed_by=self.support)
        self.assertEqual(closed.status, ChatSupportRequestStatusChoices.CLOSED)
        self.assertEqual(closed.closed_by, self.support)
        self.assertIsNotNone(closed.closed_at)

    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_new_request_notifies_active_staff(self, send_push):
        room = self.make_room()

        services.request_support(room=room, requested_by=self.customer)

        self.assertEqual(
            {call.args[0] for call in send_push.call_args_list},
            {self.support.pk, self.other_support.pk},
        )

    @patch('chat.services._notify_seller_telegram')
    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_assignee_receives_both_parties_and_support_notifies_both_parties(self, send_push, _telegram):
        room = self.make_room()
        ChatSupportRequest.objects.create(
            room=room,
            requested_by=self.customer,
            assignee=self.support,
            status=ChatSupportRequestStatusChoices.IN_PROGRESS,
            taken_at=timezone.now(),
        )

        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.customer, text='Сообщение покупателя')
        self.assertEqual({call.args[0] for call in send_push.call_args_list}, {self.owner.pk, self.support.pk})

        send_push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.owner, text='Сообщение продавца')
        self.assertEqual({call.args[0] for call in send_push.call_args_list}, {self.customer.pk, self.support.pk})

        send_push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.support, text='Ответ поддержки')
        self.assertEqual({call.args[0] for call in send_push.call_args_list}, {self.customer.pk, self.owner.pk})
        urls = {call.args[0]: call.args[1]['url'] for call in send_push.call_args_list}
        self.assertTrue(urls[self.customer.pk].startswith('/account/messages'))
        self.assertTrue(urls[self.owner.pk].startswith('/admin/chat/'))

        services.close_support_request(room=room, closed_by=self.support)
        send_push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.customer, text='После закрытия обращения')
        self.assertEqual({call.args[0] for call in send_push.call_args_list}, {self.owner.pk})

    def test_support_cannot_write_before_taking_request(self):
        room = self.make_room()
        self.request_support(room=room)

        with self.assertRaises(PermissionError):
            services.send_message(room=room, sender=self.support, text='Слишком ранний ответ')

    def test_api_lifecycle_and_room_payload(self):
        room = self.make_room()
        self.client.force_login(self.customer)

        requested = self.client.post(f'/api/chat/rooms/{room.pk}/support/request', secure=True)
        repeated = self.client.post(f'/api/chat/rooms/{room.pk}/support/request', secure=True)

        self.assertEqual(requested.status_code, 201)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(requested.json()['id'], repeated.json()['id'])

        self.client.force_login(self.support)
        taken = self.client.post(f'/api/chat/rooms/{room.pk}/support/take', secure=True)
        self.assertEqual(taken.status_code, 200)
        self.assertEqual(taken.json()['status'], ChatSupportRequestStatusChoices.IN_PROGRESS)
        self.assertEqual(taken.json()['assignee_id'], self.support.pk)

        self.client.force_login(self.customer)
        rooms = self.client.get('/api/chat/rooms', secure=True)
        self.assertEqual(rooms.status_code, 200)
        self.assertEqual(rooms.json()[0]['support_request']['assignee_id'], self.support.pk)

        self.client.force_login(self.support)
        closed = self.client.post(f'/api/chat/rooms/{room.pk}/support/close', secure=True)
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()['status'], ChatSupportRequestStatusChoices.CLOSED)

    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_support_message_api_contains_sender_name_and_role(self, _send_push):
        room = self.make_room()
        self.request_support(room=room)
        services.take_support_request(room=room, assignee=self.support)
        services.send_message(room=room, sender=self.support, text='Я подключилась к диалогу')
        self.client.force_login(self.customer)

        response = self.client.get(f'/api/chat/rooms/{room.pk}/messages', secure=True)

        self.assertEqual(response.status_code, 200)
        message = next(item for item in response.json()['results'] if item['kind'] == 'user')
        self.assertEqual(message['sender_id'], self.support.pk)
        self.assertEqual(message['sender_name'], 'Поддержка Анна')
        self.assertEqual(message['sender_role'], 'support')


# ---------------------------------------------------------------------------
# Тесты: админка чатов
# ---------------------------------------------------------------------------


class ChatAdminTests(ChatTestBase):
    def setUp(self):
        super().setUp()
        self.support = User.objects.create_user(
            username='chat-admin-support',
            email='chat-admin-support@example.com',
            phone='+79990000032',
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.support)

    def test_room_page_shows_messages_and_reply_form(self):
        room = self.make_room()
        make_message(room=room, sender=self.customer, text='Проверка истории чата')
        self.request_support(room=room)
        services.take_support_request(room=room, assignee=self.support)

        response = self.client.get(reverse('admin:chat_chatroom_change', args=(room.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Проверка истории чата')
        self.assertContains(response, 'Ответить как поддержка')

    def test_room_page_shows_full_message_text(self):
        """Длинное сообщение выводится полностью, чтобы сотруднику не приходилось открывать отдельную запись"""

        room = self.make_room()
        text = 'Начало сообщения ' + 'длинный текст ' * 30 + 'конец сообщения'
        make_message(room=room, sender=self.customer, text=text)

        response = self.client.get(reverse('admin:chat_chatroom_change', args=(room.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, text)

    def test_message_list_shows_full_message_text(self):
        """Общий список сообщений показывает полный текст по той же причине, что и вкладка комнаты"""

        room = self.make_room()
        text = 'Начало сообщения ' + 'длинный текст ' * 10 + 'конец сообщения'
        make_message(room=room, sender=self.customer, text=text)

        response = self.client.get(reverse('admin:chat_chatmessage_changelist'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, text)

    def test_room_page_sends_reply(self):
        room = self.make_room()
        self.request_support(room=room)
        services.take_support_request(room=room, assignee=self.support)

        with patch('chat.admin.services.send_message') as send_message:
            response = self.client.post(
                reverse('admin:chat_chatroom_change', args=(room.pk,)),
                {'_reply': '1', 'text': 'Ответ администратора', 'status': room.status},
                secure=True,
            )

        self.assertEqual(response.status_code, 302)
        send_message.assert_called_once_with(room=room, sender=self.support, text='Ответ администратора')

    def test_owner_can_reply_as_seller_without_support_request(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_staff'])
        self.owner.user_permissions.add(Permission.objects.get(codename='change_chatroom'))
        self.client.force_login(self.owner)
        room = self.make_room()
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        page = self.client.get(url, secure=True)
        self.assertContains(page, 'Отправить от магазина')
        with self.captureOnCommitCallbacks(execute=True), patch('chat.services._notify_message_sent'):
            response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Ответ магазина'}, secure=True)

        self.assertEqual(response.status_code, 302)
        message = room.messages.get()
        self.assertEqual(message.sender, self.owner)
        self.assertEqual(message.text, 'Ответ магазина')
        self.client.force_login(self.customer)
        history = self.client.get(f'/api/chat/rooms/{room.pk}/messages', secure=True)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()['results'][0]['sender_role'], 'seller')
        self.assertFalse(room.support_requests.exists())

    def test_active_employee_can_reply_as_seller(self):
        SellerMembership.objects.create(seller=self.seller, user=self.support)
        room = self.make_room()
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        self.assertContains(self.client.get(url, secure=True), 'Отправить от магазина')
        with patch('chat.services._notify_message_sent'):
            response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Ответ сотрудника'}, secure=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(room.messages.get().sender, self.support)

    def test_seller_reply_is_hidden_and_post_rejected_for_ineligible_users(self):
        room = self.make_room()
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))
        membership = SellerMembership.objects.create(seller=self.seller, user=self.support)
        for status, is_active in [('active', False), ('suspended', True)]:
            with self.subTest(status=status, is_active=is_active):
                membership.status = status
                membership.is_active = is_active
                membership.save()
                self.assertNotContains(self.client.get(url, secure=True), 'Отправить от магазина')
                response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Запрещённый ответ'}, secure=True)
                self.assertEqual(response.status_code, 403)

        membership.delete()
        self.assertNotContains(self.client.get(url, secure=True), 'Отправить от магазина')
        self.assertEqual(
            self.client.post(url, {'_reply_as_seller': '1', 'text': 'Чужой магазин'}, secure=True).status_code, 403
        )
        self.assertFalse(room.messages.exists())

    def test_seller_reply_requires_admin_change_permission(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_staff'])
        self.owner.user_permissions.add(Permission.objects.get(codename='view_chatroom'))
        self.client.force_login(self.owner)
        room = self.make_room()
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        self.assertNotContains(self.client.get(url, secure=True), 'Отправить от магазина')
        response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Нет прав'}, secure=True)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(room.messages.exists())

    def test_seller_reply_is_unavailable_in_support_room(self):
        SellerMembership.objects.create(seller=self.seller, user=self.support)
        room = self.make_room(seller=None, room_type=ChatRoomTypeChoices.SUPPORT)
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        self.assertNotContains(self.client.get(url, secure=True), 'Отправить от магазина')
        response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Неверная комната'}, secure=True)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(room.messages.exists())

    def test_seller_reply_rejects_invalid_text(self):
        SellerMembership.objects.create(seller=self.seller, user=self.support)
        room = self.make_room()
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        for text in ['', '   ', 'я' * 10001, 'Позвоните +79990000001']:
            with self.subTest(text=text[:30]):
                response = self.client.post(url, {'_reply_as_seller': '1', 'text': text}, secure=True)
                self.assertEqual(response.status_code, 302)
                self.assertFalse(room.messages.exists())

    def test_customer_cannot_reply_as_seller_even_with_membership(self):
        SellerMembership.objects.create(seller=self.seller, user=self.support)
        room = self.make_room(customer=self.support)
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        self.assertNotContains(self.client.get(url, secure=True), 'Отправить от магазина')
        response = self.client.post(url, {'_reply_as_seller': '1', 'text': 'Ответ покупателя'}, secure=True)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(room.messages.exists())

    def test_room_page_renders_all_attachment_types(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='Вложения к сообщению')
        attachments = (
            ('image', 'photo.jpg', 'image/jpeg'),
            ('video', 'review.mp4', 'video/mp4'),
            ('audio', 'voice.ogg', 'audio/ogg'),
            ('file', 'invoice.pdf', 'application/pdf'),
        )
        for attachment_type, name, mime_type in attachments:
            ChatAttachment.objects.create(
                message=message,
                attachment_type=attachment_type,
                file=f'chat/attachments/{name}',
                original_name=name,
                file_size=1024,
                mime_type=mime_type,
            )

        response = self.client.get(reverse('admin:chat_chatroom_change', args=(room.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<img', count=1)
        self.assertContains(response, '<video', count=1)
        self.assertContains(response, '<audio controls preload="metadata"', count=1)
        self.assertContains(response, '<div style="border-top:1px solid rgba(127,127,127,.2);', count=3)
        self.assertNotContains(response, '&lt;div style="border-top:1px solid rgba(127,127,127,.2);')
        for _, name, _ in attachments:
            self.assertContains(response, name)

    def test_room_page_can_take_and_close_support_request(self):
        room = self.make_room()
        support_request, _ = self.request_support(room=room)
        url = reverse('admin:chat_chatroom_change', args=(room.pk,))

        take_response = self.client.post(url, {'_take_support': '1', 'status': room.status}, secure=True)
        support_request.refresh_from_db()

        self.assertEqual(take_response.status_code, 302)
        self.assertEqual(support_request.status, ChatSupportRequestStatusChoices.IN_PROGRESS)
        self.assertEqual(support_request.assignee, self.support)

        close_response = self.client.post(url, {'_close_support': '1', 'status': room.status}, secure=True)
        support_request.refresh_from_db()

        self.assertEqual(close_response.status_code, 302)
        self.assertEqual(support_request.status, ChatSupportRequestStatusChoices.CLOSED)

    def test_my_support_requests_filter_only_shows_assigned_rooms(self):
        my_room = self.make_room()
        other_room = self.make_room(customer=self.other_user)
        self.request_support(room=my_room)
        services.take_support_request(room=my_room, assignee=self.support)
        self.request_support(room=other_room, requested_by=self.owner)

        response = self.client.get(
            reverse('admin:chat_chatroom_changelist'),
            {'support_request': 'mine'},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        room_ids = set(response.context['cl'].queryset.values_list('pk', flat=True))
        self.assertIn(my_room.pk, room_ids)
        self.assertNotIn(other_room.pk, room_ids)

    def test_room_list_shows_last_message_preview(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='Последний вопрос клиента')
        ChatRoom.objects.filter(pk=room.pk).update(last_message_at=message.created_at)

        response = self.client.get(reverse('admin:chat_chatroom_changelist'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Последний вопрос клиента')


class ChatRandomIdMigrationTests(TransactionTestCase):
    """Проверяет перенос существующих комнат и их сообщений на случайные ID"""

    migrate_from = [('chat', '0004_alter_chatattachment_attachment_type_and_more')]
    migrate_to = [('chat', '0005_alter_chatroom_id_chatroompin')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_rekeys_room_and_keeps_message_relations(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        user = User.objects.create_user(
            username='migration-chat-user',
            email='migration-chat-user@example.com',
            phone='+79990000020',
        )
        old_room_model = old_apps.get_model('chat', 'ChatRoom')
        old_message_model = old_apps.get_model('chat', 'ChatMessage')
        old_system_message_model = old_apps.get_model('chat', 'ChatSystemMessage')
        room = old_room_model.objects.create(customer_id=user.pk, room_type='support', status='open')
        message = old_message_model.objects.create(room_id=room.pk, sender_id=user.pk, text='До миграции')
        system_message = old_system_message_model.objects.create(
            room_id=room.pk,
            message_type='info',
            text='Система',
        )
        old_room_id = room.pk

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        new_room_model = new_apps.get_model('chat', 'ChatRoom')
        new_message_model = new_apps.get_model('chat', 'ChatMessage')
        new_system_message_model = new_apps.get_model('chat', 'ChatSystemMessage')
        new_room = new_room_model.objects.get(customer_id=user.pk)

        self.assertNotEqual(new_room.pk, old_room_id)
        self.assertGreaterEqual(new_room.pk, 100_000_000)
        self.assertEqual(new_message_model.objects.get(pk=message.pk).room_id, new_room.pk)
        self.assertEqual(new_system_message_model.objects.get(pk=system_message.pk).room_id, new_room.pk)


# ---------------------------------------------------------------------------
# Тесты: send_message
# ---------------------------------------------------------------------------


class SystemEventTests(ChatTestBase):
    def test_rejects_unknown_system_event(self):
        room = self.make_room()
        with self.assertRaisesMessage(ValueError, 'Неизвестное событие'):
            services.send_system_message(room=room, message_type='info', text='Тест', event_type='unknown')


class SendMessageTests(ChatTestBase):
    def test_send_message_creates_record(self):
        room = self.make_room()
        msg = services.send_message(room=room, sender=self.customer, text='Привет!')
        self.assertEqual(msg.text, 'Привет!')
        self.assertEqual(msg.sender, self.customer)
        self.assertEqual(msg.room, room)

    def test_send_message_updates_last_message_at(self):
        room = self.make_room()
        self.assertIsNone(room.last_message_at)
        services.send_message(room=room, sender=self.customer, text='Привет!')
        room.refresh_from_db()
        self.assertIsNotNone(room.last_message_at)

    @override_config(CHAT_MESSAGES_PAGE_SIZE=2, CHAT_MESSAGES_MAX_PAGE_SIZE=2)
    def test_message_page_size_changes_without_restart(self):
        room = self.make_room()
        for index in range(3):
            make_message(room=room, sender=self.customer, text=f'Сообщение {index}')
        self.client.force_login(self.customer)

        payload = self.client.get(f'/api/chat/rooms/{room.pk}/messages', secure=True).json()

        self.assertEqual(payload['count'], 2)
        self.assertTrue(payload['has_next'])

    def test_send_empty_message_raises(self):
        room = self.make_room()
        with self.assertRaises(ValueError):
            services.send_message(room=room, sender=self.customer, text='   ')

    def test_send_message_by_outsider_raises(self):
        room = self.make_room()
        with self.assertRaises(PermissionError):
            services.send_message(room=room, sender=self.other_user, text='Хак!')

    def test_reply_is_limited_to_the_same_room_and_returned_by_api(self):
        room = self.make_room()
        original = services.send_message(room=room, sender=self.owner, text='Исходное сообщение')
        foreign = services.send_message(room=self.make_room(), sender=self.owner, text='Чужое сообщение')

        with self.assertRaisesMessage(ValueError, 'не найдено в этой комнате'):
            services.send_message(room=room, sender=self.customer, text='Ответ', reply_to_id=foreign.pk)

        self.client.force_login(self.customer)
        response = self.client.post(
            f'/api/chat/rooms/{room.pk}/messages',
            data=json.dumps({'text': 'Ответ', 'reply_to_id': original.pk}),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['reply_to']['id'], original.pk)
        self.assertEqual(response.json()['reply_to']['text'], 'Исходное сообщение')
        self.assertEqual(ChatMessage.objects.get(pk=response.json()['id']).reply_to_id, original.pk)

    def test_blocks_contacts_and_messengers_but_allows_vin_and_regular_links(self):
        room = self.make_room()
        blocked = (
            'Позвоните +7 (999) 123-45-67',
            'Почта buyer@example.com',
            'Напишите в Telegram',
            'Мой аккаунт @outside_user',
            'https://t.me/outside_user',
        )

        for text in blocked:
            with self.subTest(text=text), self.assertRaises(services.ChatMessageBlockedError):
                services.send_message(room=room, sender=self.customer, text=text)

        message = services.send_message(
            room=room,
            sender=self.customer,
            text='VIN JHMCM56557C404453, описание https://www.autotrade.su/',
        )
        self.assertIn('JHMCM56557C404453', message.text)

    def test_blocked_message_api_has_stable_error_code(self):
        room = self.make_room()
        self.client.force_login(self.customer)

        response = self.client.post(
            f'/api/chat/rooms/{room.pk}/messages',
            data=json.dumps({'text': 'Напишите мне в WhatsApp'}),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'chat_message_blocked')
        self.assertFalse(ChatMessage.objects.filter(room=room).exists())

    def test_message_notification_waits_for_commit_and_is_discarded_on_rollback(self):
        room = self.make_room()
        with patch('chat.services._notify_message_sent') as notify:
            with self.captureOnCommitCallbacks(execute=True):
                message = services.send_message(room=room, sender=self.customer, text='Сообщение')
                notify.assert_not_called()
            notify.assert_called_once_with(room=room, message=message)
            notify.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(ValueError), transaction.atomic():
                    services.send_message(room=room, sender=self.customer, text='Откат')
                    raise ValueError('rollback')
            notify.assert_not_called()
        self.assertFalse(ChatMessage.objects.filter(room=room, text='Откат').exists())

    def test_system_message_is_not_pushed_on_rollback(self):
        room = self.make_room()
        with patch('chat.services._push_message_to_websocket') as push:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(ValueError), transaction.atomic():
                    services.send_system_message(room=room, message_type='info', text='Откат')
                    raise ValueError('rollback')
            push.assert_not_called()

    @patch('chat.services._notify_message_sent')
    def test_attachment_only_message_is_created_atomically(self, notify):
        room = self.make_room()
        file = SimpleUploadedFile('document.pdf', b'pdf', content_type='application/pdf')

        with self.captureOnCommitCallbacks(execute=True):
            message = services.send_message_with_attachment(
                room=room,
                sender=self.customer,
                file=file,
                original_name=file.name,
                mime_type=file.content_type,
            )

        self.assertEqual(message.text, '')
        self.assertEqual(message.attachments.get().original_name, 'document.pdf')
        notify.assert_called_once_with(room=room, message=message)

    def test_upload_rechecks_deleted_room_and_removes_unattached_file(self):
        room = self.make_room()
        file = SimpleUploadedFile('notes.txt', b'notes', content_type='text/plain')
        storage = ChatAttachment._meta.get_field('file').storage

        def upload(*args, **kwargs):
            ChatRoom.objects.filter(pk=room.pk).update(is_active=False)
            return 'chat/rejected.txt'

        with patch.object(storage, 'save', side_effect=upload), patch.object(storage, 'delete') as delete:
            with self.assertRaises(PermissionError):
                services.send_message_with_attachment(
                    room=room, sender=self.customer, file=file, original_name=file.name, mime_type=file.content_type
                )
        self.assertFalse(ChatMessage.objects.filter(room=room).exists())
        delete.assert_called_once_with('chat/rejected.txt')

    @patch('chat.services._notify_message_sent')
    def test_attachment_message_endpoint_accepts_empty_text(self, _notify):
        room = self.make_room()
        self.client.force_login(self.customer)

        response = self.client.post(
            f'/api/chat/rooms/{room.pk}/messages/attachment',
            data={'file': image_upload()},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['text'], '')
        self.assertEqual(response.json()['attachments'][0]['original_name'], 'photo.jpg')

    @patch('chat.services._notify_message_sent')
    def test_image_message_is_stored_as_webp(self, _notify):
        room = self.make_room()
        file = image_upload('photo.png', 'PNG')
        message = services.send_message_with_attachment(
            room=room, sender=self.customer, file=file, original_name=file.name, mime_type=file.content_type
        )
        attachment = message.attachments.get()
        self.assertEqual(attachment.original_name, 'photo.png')
        self.assertTrue(attachment.file.name.endswith('.webp'))
        self.assertEqual(attachment.mime_type, 'image/webp')
        with attachment.file.open('rb') as stored:
            content = stored.read()
        self.assertEqual(attachment.file_size, len(content))
        with Image.open(BytesIO(content)) as image:
            self.assertEqual(image.format, 'WEBP')
            self.assertEqual(image.size, (32, 24))

    def test_animated_gif_is_preserved(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='Фото')
        file = image_upload('animated.gif', 'GIF', animated=True)
        original = file.read()
        file.seek(0)
        attachment = services.attach_file(
            message=message, file=file, original_name=file.name, mime_type=file.content_type
        )
        self.assertTrue(attachment.file.name.endswith('.gif'))
        self.assertEqual(attachment.mime_type, 'image/gif')
        self.assertEqual(attachment.file_size, len(original))
        with attachment.file.open('rb') as stored:
            self.assertEqual(stored.read(), original)

    def test_invalid_image_is_rejected_before_message_creation(self):
        room = self.make_room()
        file = SimpleUploadedFile('bad.jpg', b'not an image', content_type='image/jpeg')
        with self.assertRaisesMessage(ValueError, 'поддерживаемым изображением'):
            services.send_message_with_attachment(
                room=room, sender=self.customer, file=file, original_name=file.name, mime_type=file.content_type
            )
        self.assertFalse(ChatMessage.objects.filter(room=room).exists())

    def test_seller_owner_can_send(self):
        room = self.make_room()
        msg = services.send_message(room=room, sender=self.owner, text='Ответ продавца')
        self.assertEqual(msg.sender, self.owner)

    def test_seller_member_can_send(self):
        member = User.objects.create_user(
            username='chat-member',
            email='chat-member@example.com',
            phone='+79990000004',
        )
        SellerMembership.objects.create(seller=self.seller, user=member, status='active')
        room = self.make_room()
        msg = services.send_message(room=room, sender=member, text='От сотрудника')
        self.assertEqual(msg.sender, member)

    def test_attach_file_pushes_updated_message(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='Фото')
        file = image_upload()
        storage = ChatAttachment._meta.get_field('file').storage
        with (
            patch.object(storage, 'save', return_value='chat/attachments/photo.jpg'),
            patch('chat.services._push_message_to_websocket') as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = services.attach_file(
                message=message, file=file, original_name=file.name, mime_type=file.content_type
            )
        self.assertEqual(result.message_id, message.pk)
        self.assertTrue(ChatAttachment.objects.filter(pk=result.pk).exists())
        push.assert_called_once_with(room=room, message=message, event='message.updated')

    def test_existing_message_upload_rechecks_deletion_and_discards_file(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='Фото')
        file = image_upload()
        storage = ChatAttachment._meta.get_field('file').storage

        def upload(*args, **kwargs):
            ChatRoom.objects.filter(pk=room.pk).update(is_active=False)
            return 'chat/attachments/rejected.jpg'

        with (
            patch.object(storage, 'save', side_effect=upload),
            patch.object(storage, 'delete') as delete,
            patch('chat.services._push_message_to_websocket') as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with self.assertRaises(PermissionError):
                services.attach_file(message=message, file=file, original_name=file.name, mime_type=file.content_type)
        self.assertFalse(ChatAttachment.objects.filter(message=message).exists())
        delete.assert_called_once_with('chat/attachments/rejected.jpg')
        push.assert_not_called()

    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_customer_message_notifies_active_seller_users(self, send_push):
        member = User.objects.create_user(
            username='chat-push-member', email='chat-push-member@example.com', phone='+79990000007'
        )
        suspended = User.objects.create_user(
            username='chat-push-suspended', email='chat-push-suspended@example.com', phone='+79990000008'
        )
        SellerMembership.objects.create(seller=self.seller, user=member, status='active')
        SellerMembership.objects.create(seller=self.seller, user=suspended, status='suspended')

        room = self.make_room()
        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.customer, text='Есть вопрос')

        self.assertEqual({call.args[0] for call in send_push.call_args_list}, {self.owner.pk, member.pk})
        self.assertTrue(all(call.args[1]['url'].startswith('/admin/chat/') for call in send_push.call_args_list))
        self.assertTrue(all(call.args[1]['title'] == 'Новое сообщение' for call in send_push.call_args_list))

    @patch('chat.services._push_room_event')
    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_seller_message_notifies_customer(self, send_push, push_event):
        room = self.make_room()
        SellerMembership.objects.create(seller=self.seller, user=self.other_user, status='active')

        for sender in (self.owner, self.other_user):
            with self.subTest(sender=sender.pk):
                send_push.reset_mock()
                push_event.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    services.send_message(room=room, sender=sender, text='Ответ продавца')

                send_push.assert_called_once()
                user_id, payload = send_push.call_args.args
                self.assertEqual(user_id, self.customer.pk)
                self.assertEqual(payload['title'], self.seller.name)
                self.assertEqual(payload['data']['room_id'], room.pk)
                self.assertEqual(payload['url'], second=f'/account/messages?room={room.pk}')
                event = push_event.call_args.kwargs['event']
                self.assertIn(self.customer.pk, push_event.call_args.kwargs['recipient_ids'])
                self.assertEqual(event['sender_name'], self.seller.name)
                self.assertEqual(event['sender_id'], sender.pk)

    def test_seller_name_is_consistent_in_api_history_replies_and_room_preview(self):
        room = self.make_room()
        self.client.force_login(self.owner)
        response = self.client.post(
            f'/api/chat/rooms/{room.pk}/messages',
            json.dumps({'text': 'Ответ магазина'}),
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['sender_name'], self.seller.name)
        original_id = response.json()['id']
        self.client.force_login(self.customer)
        preview = self.client.get('/api/chat/rooms', secure=True).json()[0]['last_message']
        self.assertEqual(preview['sender_name'], self.seller.name)
        services.send_message(room=room, sender=self.customer, text='Спасибо', reply_to_id=original_id)
        history = self.client.get(f'/api/chat/rooms/{room.pk}/messages', secure=True).json()['results']
        self.assertEqual(history[0]['sender_name'], self.seller.name)
        self.assertEqual(history[1]['sender_name'], self.customer.username)
        self.assertEqual(history[1]['reply_to']['sender_name'], self.seller.name)

        loaded_room = ChatRoom.objects.select_related('seller').get(pk=room.pk)
        messages = list(room.messages.select_related('sender', 'reply_to__sender').prefetch_related('attachments'))
        with self.assertNumQueries(0):
            for message in messages:
                serialize_message(message, room=loaded_room)

    @patch('services.webpush.tasks.send_user_push_task.delay')
    def test_support_message_from_customer_notifies_staff(self, send_push):
        staff = User.objects.create_user(
            username='chat-support',
            email='chat-support@example.com',
            phone='+79990000009',
            is_staff=True,
            is_superuser=True,
        )
        room = self.make_room(seller=None, room_type=ChatRoomTypeChoices.SUPPORT)

        with self.captureOnCommitCallbacks(execute=True):
            services.send_message(room=room, sender=self.customer, text='Нужна помощь')

        self.assertIn(staff.pk, {call.args[0] for call in send_push.call_args_list})


# ---------------------------------------------------------------------------
# Тесты: unread-счётчики
# ---------------------------------------------------------------------------


class UnreadCountTests(ChatTestBase):
    def test_unread_count_for_owner(self):
        room = self.make_room()
        services.send_message(room=room, sender=self.customer, text='Вопрос 1')
        services.send_message(room=room, sender=self.customer, text='Вопрос 2')
        # Для владельца оба сообщения непрочитаны (отправлены покупателем)
        cnt = services.get_unread_count(room=room, user=self.owner)
        self.assertEqual(cnt, 2)

    def test_unread_count_for_customer(self):
        room = self.make_room()
        services.send_message(room=room, sender=self.customer, text='Вопрос')
        # Клиент сам отправил — для него непрочитанных нет
        cnt = services.get_unread_count(room=room, user=self.customer)
        self.assertEqual(cnt, 0)

    def test_mark_room_read_clears_unread(self):
        room = self.make_room()
        services.send_message(room=room, sender=self.customer, text='Вопрос')
        updated = services.mark_room_read(room=room, user=self.owner)
        self.assertEqual(updated, 1)
        cnt = services.get_unread_count(room=room, user=self.owner)
        self.assertEqual(cnt, 0)

    def test_get_unread_counts_for_rooms(self):
        room1 = self.make_room()
        room2 = ChatRoom.objects.create(
            customer=self.other_user,
            seller=self.seller,
            room_type=ChatRoomTypeChoices.SELLER_CUSTOMER,
            status=ChatRoomStatusChoices.OPEN,
        )
        services.send_message(room=room1, sender=self.customer, text='Msg 1')
        services.send_message(room=room1, sender=self.customer, text='Msg 2')
        services.send_message(room=room2, sender=self.other_user, text='Msg 3')

        counts = services.get_unread_counts_for_rooms(room_ids=[room1.pk, room2.pk], user=self.owner)
        self.assertEqual(counts[room1.pk], 2)
        self.assertEqual(counts[room2.pk], 1)

    def test_mark_read_permission_denied_for_outsider(self):
        room = self.make_room()
        with self.assertRaises(PermissionError):
            services.mark_room_read(room=room, user=self.other_user)


# ---------------------------------------------------------------------------
# Тесты: is_room_member
# ---------------------------------------------------------------------------


class RoomMembershipTests(ChatTestBase):
    def test_customer_is_member(self):
        room = self.make_room()
        self.assertTrue(services.is_room_member(room, self.customer))

    def test_owner_is_member(self):
        room = self.make_room()
        self.assertTrue(services.is_room_member(room, self.owner))

    def test_outsider_is_not_member(self):
        room = self.make_room()
        self.assertFalse(services.is_room_member(room, self.other_user))

    def test_staff_is_member(self):
        room = self.make_room()
        self.other_user.is_staff = True
        self.other_user.save()
        self.assertTrue(services.is_room_member(room, self.other_user))

    def test_active_seller_membership_grants_access(self):
        room = self.make_room()
        member = User.objects.create_user(
            username='chat-m2',
            email='chat-m2@example.com',
            phone='+79990000005',
        )
        self.assertFalse(services.is_room_member(room, member))
        SellerMembership.objects.create(seller=self.seller, user=member, status='active')
        self.assertTrue(services.is_room_member(room, member))

    def test_suspended_membership_denied(self):
        room = self.make_room()
        member = User.objects.create_user(
            username='chat-m3',
            email='chat-m3@example.com',
            phone='+79990000006',
        )
        SellerMembership.objects.create(seller=self.seller, user=member, status='suspended')
        self.assertFalse(services.is_room_member(room, member))


# ---------------------------------------------------------------------------
# Документация WebSocket
# ---------------------------------------------------------------------------


class ChatWebSocketDocumentationTests(TestCase):
    def test_documentation_is_superuser_only(self):
        response = self.client.get('/api/chat/websocket-docs/', secure=True)
        self.assertEqual(response.status_code, 302)

    def test_superuser_sees_complete_protocol(self):
        user = User.objects.create_superuser(
            username='chat-docs-admin',
            email='chat-docs-admin@example.com',
            phone='+79990000009',
            password='test-password',
        )
        self.client.force_login(user)

        response = self.client.get('/api/chat/websocket-docs/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/ws/chat/')
        self.assertContains(response, 'typing.start')
        self.assertContains(response, '5 секунд')
        self.assertContains(response, 'chat.message')
        self.assertContains(response, 'chat.room.deleted')
        self.assertContains(response, 'chat.room.read')
        self.assertContains(response, 'chat.presence')
        self.assertNotContains(response, 'room.subscribe')


# ---------------------------------------------------------------------------
# Smoke-тест WebSocket consumer
# ---------------------------------------------------------------------------


class ChatConsumerSmokeTest(TransactionTestCase):
    """Проверяем, что consumer отклоняет подключение к чужой комнате.

    TransactionTestCase нужен: database_sync_to_async запускает DB-запросы
    в отдельном потоке, который не видит незакоммиченные данные TestCase-транзакции.
    """

    async def receive_event(self, socket, event_type):
        for _ in range(20):
            event = await socket.receive_json_from(timeout=2)
            if event['type'] == event_type:
                return event
            self.assertEqual(event['type'], 'chat.presence')
        raise AssertionError(f'Не получено событие {event_type}')

    def tearDown(self):
        # database_sync_to_async выполняет DB-запросы в постоянном thread-sensitive
        # потоке asgiref. Открытое там соединение НЕ закрывается connections.close_all()
        # из основного потока (connections — thread-local), поэтому сессия остаётся
        # висеть и teardown-runner не может дропнуть тестовую БД.
        # Закрываем соединение на том же потоке executor'а.
        import asyncio

        from django.db import connections

        from channels.db import database_sync_to_async

        asyncio.run(database_sync_to_async(connections.close_all)())
        connections.close_all()
        super().tearDown()

    def setUp(self):
        self.customer = User.objects.create_user(
            username='ws-customer',
            email='ws-customer@example.com',
            phone='+79990000010',
        )
        self.other = User.objects.create_user(
            username='ws-other',
            email='ws-other@example.com',
            phone='+79990000011',
        )
        self.owner = User.objects.create_user(
            username='ws-owner',
            email='ws-owner@example.com',
            phone='+79990000012',
        )
        country, _ = Country.objects.get_or_create(name='Россия', iso_code='RU')
        district, _ = District.objects.get_or_create(name='Сибирский')
        region, _ = Region.objects.get_or_create(
            country=country,
            district=district,
            name='Новосибирская область',
            iso_code='RU-NVS',
        )
        city, _ = City.objects.get_or_create(
            region=region, name='Новосибирск', defaults={'location': Point(82.9346, 54.9884)}
        )
        self.seller = Seller.objects.create(
            owner=self.owner,
            name='WS Продавец',
            slug='ws-seller',
            inn='7707083800',
            kpp='770701099',
            ogrn='1027700132100',
        )
        SellerBranch.objects.create(seller=self.seller, city=city)
        self.room = ChatRoom.objects.create(
            customer=self.customer,
            seller=self.seller,
            room_type=ChatRoomTypeChoices.SELLER_CUSTOMER,
            status=ChatRoomStatusChoices.OPEN,
        )

    def test_concurrent_sends_allocate_distinct_ordered_positions(self):
        from threading import Barrier
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connections

        start = Barrier(2)

        def send(sender):
            try:
                start.wait(timeout=5)
                return services.send_message(room=self.room, sender=sender, text='Сообщение').position
            finally:
                connections.close_all()

        with patch('chat.services._notify_message_sent'), ThreadPoolExecutor(max_workers=2) as pool:
            positions = list(pool.map(send, [self.customer, self.owner]))
        self.assertEqual(sorted(positions), [1, 2])
        self.room.refresh_from_db()
        self.assertEqual(self.room.last_message_position, 2)

    def test_concurrent_reads_keep_furthest_position(self):
        from threading import Barrier
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connections

        with patch('chat.services._notify_message_sent'):
            messages = [services.send_message(room=self.room, sender=self.owner, text=str(i)) for i in range(3)]
        start = Barrier(2)

        def read(message):
            try:
                start.wait(timeout=5)
                return services.mark_room_read(room=self.room, user=self.customer, last_message_id=message.pk)
            finally:
                connections.close_all()

        with patch('chat.services._push_room_event'), ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(read, [messages[0], messages[-1]]))
        self.assertEqual(sum(counts), 3)
        self.room.refresh_from_db()
        self.assertEqual(self.room.customer_read_position, 3)

    def test_outsider_can_connect_but_cannot_send_typing_to_room(self):
        import asyncio

        from django.test import override_settings

        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def connect(user):
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = user
            connected, _code = await communicator.connect()
            self.assertTrue(connected)
            return communicator

        async def run():
            socket = await connect(self.other)
            await socket.send_json_to({'type': 'typing.start', 'room_id': self.room.pk})
            error = await socket.receive_json_from(timeout=1)
            await socket.disconnect()
            return error

        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}):
            error = asyncio.run(run())

        self.assertEqual(error['type'], 'chat.error')
        self.assertEqual(error['code'], 'room_unavailable')

    def test_single_socket_sends_global_presence_and_typing_without_subscription(self):
        import asyncio

        from django.test import override_settings

        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def connect(user):
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = user
            connected, _code = await communicator.connect()
            self.assertTrue(connected)
            return communicator

        async def run():
            customer_socket = await connect(self.customer)
            owner_socket = await connect(self.owner)
            owner_online = await customer_socket.receive_json_from(timeout=1)
            customer_online = await owner_socket.receive_json_from(timeout=1)

            await owner_socket.send_json_to({'type': 'typing.start', 'room_id': self.room.pk})
            typing = await customer_socket.receive_json_from(timeout=1)
            await owner_socket.disconnect()
            disconnect_events = []
            while len(disconnect_events) < 4:
                disconnect_events.append(await customer_socket.receive_json_from(timeout=1))
                has_typing_stop = any(
                    event['type'] == 'chat.typing' and not event['is_typing'] for event in disconnect_events
                )
                has_presence_offline = any(
                    event['type'] == 'chat.presence' and not event['is_online'] for event in disconnect_events
                )
                if has_typing_stop and has_presence_offline:
                    break
            await customer_socket.disconnect()
            return owner_online, customer_online, typing, disconnect_events

        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}):
            result = asyncio.run(run())

        owner_online, customer_online, typing, disconnect_events = result
        typing_stopped = next(
            event for event in disconnect_events if event['type'] == 'chat.typing' and not event['is_typing']
        )
        owner_offline = next(
            event for event in disconnect_events if event['type'] == 'chat.presence' and not event['is_online']
        )

        self.assertEqual(owner_online['type'], 'chat.presence')
        self.assertEqual(owner_online['user_id'], self.owner.pk)
        self.assertTrue(owner_online['is_online'])
        self.assertNotIn('room_id', owner_online)
        self.assertEqual(customer_online['user_id'], self.customer.pk)
        self.assertEqual(typing['type'], 'chat.typing')
        self.assertEqual(typing['user_id'], self.owner.pk)
        self.assertTrue(typing['is_typing'])
        self.assertFalse(typing_stopped['is_typing'])
        self.assertEqual(owner_offline['connection_id'], owner_online['connection_id'])
        self.assertFalse(owner_offline['is_online'])

    def test_typing_stops_automatically_after_timeout(self):
        import asyncio

        from django.test import override_settings

        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def connect(user):
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = user
            connected, _code = await communicator.connect()
            self.assertTrue(connected)
            return communicator

        async def run():
            customer_socket = await connect(self.customer)
            owner_socket = await connect(self.owner)
            await customer_socket.receive_json_from(timeout=1)
            await owner_socket.receive_json_from(timeout=1)

            await owner_socket.send_json_to({'type': 'typing.start', 'room_id': self.room.pk})
            typing_events = []
            while len(typing_events) < 2:
                event = await customer_socket.receive_json_from(timeout=1)
                if event['type'] == 'chat.typing':
                    typing_events.append(event)

            await owner_socket.disconnect()
            await customer_socket.disconnect()
            return typing_events

        channel_layers = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
        with (
            override_settings(CHANNEL_LAYERS=channel_layers),
            patch('chat.consumers.TYPING_TIMEOUT_SECONDS', 0.01),
        ):
            started, stopped = asyncio.run(run())

        self.assertTrue(started['is_typing'])
        self.assertFalse(stopped['is_typing'])
        self.assertEqual(stopped['room_id'], self.room.pk)

    def test_socket_validates_payload_and_rejects_unsupported_events(self):
        import asyncio

        from django.test import override_settings

        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def run():
            socket = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            socket.scope['user'] = self.customer
            connected, _code = await socket.connect()
            self.assertTrue(connected)
            await socket.send_json_to({'type': 'room.subscribe', 'room_id': self.room.pk, 'extra': True})
            invalid = await socket.receive_json_from(timeout=1)
            await socket.send_json_to({'type': 'room.subscribe', 'room_id': self.room.pk})
            unsupported = await socket.receive_json_from(timeout=1)
            await socket.disconnect()
            return invalid, unsupported

        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}):
            invalid, unsupported = asyncio.run(run())

        self.assertEqual(invalid['code'], 'invalid_payload')
        self.assertEqual(unsupported['code'], 'unsupported_event')

    def test_member_receives_new_message_event(self):
        """Новое REST-сообщение доставляется участнику комнаты через WebSocket"""
        import asyncio

        from django.test import override_settings

        from channels.db import database_sync_to_async
        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def run():
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = self.customer
            connected, _code = await communicator.connect()
            self.assertTrue(connected)

            message = await database_sync_to_async(services.send_message)(
                room=self.room,
                sender=self.owner,
                text='Ответ продавца',
            )
            created_event = await communicator.receive_json_from(timeout=1)

            def attach_and_push():
                ChatAttachment.objects.create(
                    message=message,
                    attachment_type=ChatAttachmentTypeChoices.IMAGE,
                    file='chat/attachments/ws-photo.jpg',
                    original_name='ws-photo.jpg',
                    file_size=123,
                    mime_type='image/jpeg',
                )
                services._push_message_to_websocket(
                    room=self.room,
                    message=message,
                    event='message.updated',
                )

            await database_sync_to_async(attach_and_push)()
            updated_event = await communicator.receive_json_from(timeout=1)
            await database_sync_to_async(services.send_system_message)(
                room=self.room,
                message_type='info',
                text='Статус заказа изменён',
            )
            system_event = await communicator.receive_json_from(timeout=1)
            await communicator.disconnect()
            return created_event, updated_event, system_event

        with (
            override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}),
            patch('chat.services._notify_incoming_webpush'),
        ):
            created_event, updated_event, system_event = asyncio.run(run())

        self.assertEqual(created_event['type'], 'chat.message')
        self.assertEqual(created_event['event'], 'message.created')
        self.assertEqual(created_event['room_id'], self.room.pk)
        self.assertEqual(created_event['sender_id'], self.owner.pk)
        self.assertEqual(created_event['sender_role'], 'seller')
        self.assertEqual(created_event['text'], 'Ответ продавца')
        self.assertEqual(created_event['attachments'], [])
        self.assertEqual(created_event['kind'], 'user')

        self.assertEqual(updated_event['event'], 'message.updated')
        self.assertEqual(updated_event['message_id'], created_event['message_id'])
        self.assertEqual(updated_event['attachments'][0]['attachment_type'], 'image')
        self.assertEqual(updated_event['attachments'][0]['original_name'], 'ws-photo.jpg')
        self.assertEqual(updated_event['attachments'][0]['file_size'], 123)
        self.assertEqual(updated_event['attachments'][0]['mime_type'], 'image/jpeg')
        self.assertIn('chat/attachments/ws-photo.jpg', updated_event['attachments'][0]['url'])
        self.assertEqual(system_event['type'], 'chat.message')
        self.assertEqual(system_event['kind'], 'system')

    def test_user_connection_receives_messages_from_all_own_rooms_only(self):
        """Персональный сокет получает входящие сообщения только доступного пользователю чата"""
        import asyncio

        from django.test import override_settings

        from channels.db import database_sync_to_async
        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        second_room = ChatRoom.objects.create(
            customer=self.customer,
            seller=self.seller,
            room_type=ChatRoomTypeChoices.SELLER_CUSTOMER,
            status=ChatRoomStatusChoices.OPEN,
        )

        async def connect(user):
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = user
            connected, _code = await communicator.connect()
            self.assertTrue(connected)
            return communicator

        async def run():
            customer_socket = await connect(self.customer)
            outsider_socket = await connect(self.other)

            await database_sync_to_async(services.send_message)(
                room=self.room,
                sender=self.owner,
                text='Сообщение в первом чате',
            )
            await database_sync_to_async(services.send_message)(
                room=second_room,
                sender=self.owner,
                text='Сообщение во втором чате',
            )
            events = [
                await customer_socket.receive_json_from(timeout=1),
                await customer_socket.receive_json_from(timeout=1),
            ]
            outsider_received = not await outsider_socket.receive_nothing(timeout=0.1)
            await customer_socket.disconnect()
            await outsider_socket.disconnect()
            return events, outsider_received

        with (
            override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}),
            patch('chat.services._notify_incoming_webpush'),
        ):
            events, outsider_received = asyncio.run(run())

        self.assertEqual({event['type'] for event in events}, {'chat.message'})
        self.assertEqual({event['room_id'] for event in events}, {self.room.pk, second_room.pk})
        self.assertEqual({event['sender_id'] for event in events}, {self.owner.pk})
        self.assertFalse(outsider_received)

    def test_user_connection_rejects_anonymous(self):
        """Персональный сокет недоступен без аутентификации"""
        import asyncio

        from django.test import override_settings
        from django.contrib.auth.models import AnonymousUser

        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def run():
            communicator = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
            communicator.scope['user'] = AnonymousUser()
            return await communicator.connect()

        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}):
            connected, code = asyncio.run(run())

        self.assertFalse(connected)
        self.assertEqual(code, 4001)

    def test_room_deletion_reaches_all_devices_including_initiator(self):
        """Удаление приходит двум устройствам инициатора и продавцу, но не постороннему"""
        import asyncio

        from django.test import override_settings

        from channels.db import database_sync_to_async
        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def run():
            sockets = []
            try:
                for user in (self.customer, self.customer, self.owner, self.other):
                    socket = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
                    socket.scope['user'] = user
                    connected, _ = await socket.connect()
                    self.assertTrue(connected)
                    sockets.append(socket)
                for socket in sockets:
                    while not await socket.receive_nothing(timeout=0.05):
                        await socket.receive_json_from(timeout=1)
                await database_sync_to_async(services.delete_room)(room=self.room, deleted_by=self.customer)
                events = [await self.receive_event(socket, 'chat.room.deleted') for socket in sockets[:3]]
                self.assertTrue(await sockets[3].receive_nothing(timeout=0.1))
                return events
            finally:
                for socket in sockets:
                    await socket.disconnect()

        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}):
            events = asyncio.run(run())
        expected = {'type': 'chat.room.deleted', 'room_id': self.room.pk, 'is_active': False}
        self.assertEqual(events, [expected, expected, expected])

    def test_messages_and_read_positions_reach_all_devices(self):
        """Оба устройства автора и читателя получают сообщение и отметку прочтения"""
        import asyncio

        from django.test import override_settings

        from channels.db import database_sync_to_async
        from channels.testing import WebsocketCommunicator

        from chat.consumers import ChatConsumer

        async def run():
            sockets = []
            try:
                for user in (self.customer, self.customer, self.owner, self.owner, self.other):
                    socket = WebsocketCommunicator(ChatConsumer.as_asgi(), '/ws/chat/')
                    socket.scope['user'] = user
                    connected, _ = await socket.connect()
                    self.assertTrue(connected)
                    sockets.append(socket)
                for socket in sockets:
                    while not await socket.receive_nothing(timeout=0.05):
                        await socket.receive_json_from(timeout=1)
                message = await database_sync_to_async(services.send_message)(
                    room=self.room,
                    sender=self.owner,
                    text='Ответ продавца',
                )
                for socket in sockets[:4]:
                    event = await self.receive_event(socket, 'chat.message')
                    self.assertEqual(event['type'], 'chat.message')
                    self.assertEqual(event['message_id'], message.pk)
                await database_sync_to_async(services.mark_room_read)(room=self.room, user=self.customer)
                receipts = [await self.receive_event(socket, 'chat.room.read') for socket in sockets[:4]]
                for receipt in receipts:
                    self.assertEqual(receipt['type'], 'chat.room.read')
                    self.assertEqual(receipt['reader_role'], 'customer')
                    self.assertEqual(receipt['position'], message.position)
                self.assertTrue(await sockets[4].receive_nothing(timeout=0.1))
                updated = await database_sync_to_async(services.mark_room_read)(room=self.room, user=self.customer)
                self.assertEqual(updated, 0)
                self.assertTrue(await sockets[0].receive_nothing(timeout=0.1))
            finally:
                for socket in sockets:
                    await socket.disconnect()

        with (
            override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}),
            patch('chat.services._notify_incoming_webpush'),
        ):
            asyncio.run(run())
