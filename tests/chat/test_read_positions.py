from unittest.mock import patch

from django.db import transaction

from chat import services
from chat.models import ChatRoom
from seller.models import SellerMembership
from tests.chat.test_app import ChatTestBase, make_message


class ReadPositionTests(ChatTestBase):
    def setUp(self):
        super().setUp()
        self.room = self.make_room()

    def test_partial_read_and_stale_boundary_are_monotonic(self):
        messages = [make_message(room=self.room, sender=self.owner, text=str(i)) for i in range(3)]
        with patch('chat.services._push_room_event') as push, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(
                services.mark_room_read(room=self.room, user=self.customer, last_message_id=messages[1].pk), 2
            )
            self.assertEqual(
                services.mark_room_read(room=self.room, user=self.customer, last_message_id=messages[0].pk), 0
            )
            push.assert_not_called()
        push.assert_called_once_with(
            event={
                'type': 'chat.room.read',
                'room_id': self.room.pk,
                'reader_role': 'customer',
                'position': messages[1].position,
            },
            recipient_ids={self.owner.pk, self.customer.pk},
        )
        self.assertEqual(services.get_unread_count(room=self.room, user=self.customer), 1)
        self.room.refresh_from_db()
        self.assertEqual(self.room.customer_read_position, messages[1].position)

    def test_repeated_read_and_empty_room_do_not_emit_events(self):
        with patch('chat.services._push_room_event') as push, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.mark_room_read(room=self.room, user=self.customer), 0)
            make_message(room=self.room, sender=self.owner, text='Ответ')
            self.assertEqual(services.mark_room_read(room=self.room, user=self.customer), 1)
            self.assertEqual(services.mark_room_read(room=self.room, user=self.customer), 0)
        push.assert_called_once()

    def test_seller_employees_share_one_marker_and_do_not_count_own_party(self):
        SellerMembership.objects.create(seller=self.seller, user=self.other_user, status='active')
        incoming = make_message(room=self.room, sender=self.customer, text='Вопрос')
        make_message(room=self.room, sender=self.other_user, text='Ответ сотрудника')
        self.assertEqual(services.get_unread_count(room=self.room, user=self.owner), 1)
        self.assertEqual(services.mark_room_read(room=self.room, user=self.other_user, last_message_id=incoming.pk), 1)
        self.assertEqual(services.get_unread_count(room=self.room, user=self.owner), 0)
        self.assertEqual(services.get_unread_count(room=self.room, user=self.customer), 1)

    def test_support_has_no_marker_unread_counter_or_read_event(self):
        self.other_user.is_staff = True
        self.other_user.save(update_fields=['is_staff'])
        make_message(room=self.room, sender=self.owner, text='Ответ')
        with patch('chat.services._push_room_event') as push, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(services.mark_room_read(room=self.room, user=self.other_user), 0)
        self.assertEqual(services.get_unread_count(room=self.room, user=self.other_user), 0)
        push.assert_not_called()
        self.room.refresh_from_db()
        self.assertEqual(services.get_read_positions(self.room), {'customer': 0, 'seller': 0})

    def test_support_messages_are_unread_for_both_parties_independently(self):
        self.other_user.is_staff = True
        self.other_user.save(update_fields=['is_staff'])
        make_message(room=self.room, sender=self.other_user, text='Сообщение поддержки')
        self.assertEqual(services.get_unread_count(room=self.room, user=self.customer), 1)
        self.assertEqual(services.get_unread_count(room=self.room, user=self.owner), 1)
        services.mark_room_read(room=self.room, user=self.customer)
        self.assertEqual(services.get_unread_count(room=self.room, user=self.owner), 1)

    def test_system_boundary_advances_marker_without_counting_system_as_unread(self):
        make_message(room=self.room, sender=self.owner, text='Ответ')
        system = make_message(room=self.room, kind='system', message_type='info', text='Система')
        self.assertEqual(services.mark_room_read(room=self.room, user=self.customer, last_message_id=system.pk), 1)
        self.room.refresh_from_db()
        self.assertEqual(self.room.customer_read_position, system.position)

    def test_access_foreign_boundary_and_inactive_room(self):
        with self.assertRaises(PermissionError):
            services.mark_room_read(room=self.room, user=self.other_user)
        foreign = make_message(room=self.make_room(customer=self.other_user), sender=self.owner, text='Чужое')
        with self.assertRaises(ValueError):
            services.mark_room_read(room=self.room, user=self.customer, last_message_id=foreign.pk)
        ChatRoom.objects.filter(pk=self.room.pk).update(is_active=False)
        with self.assertRaises(PermissionError):
            services.mark_room_read(room=self.room, user=self.customer)

    def test_read_rollback_preserves_marker_and_does_not_notify(self):
        make_message(room=self.room, sender=self.owner, text='Ответ')
        with patch('chat.services._push_room_event') as push, self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                services.mark_room_read(room=self.room, user=self.customer)
                raise RuntimeError('rollback')
        self.room.refresh_from_db()
        self.assertEqual(self.room.customer_read_position, 0)
        push.assert_not_called()

    def test_read_api_and_history_expose_same_markers(self):
        message = make_message(room=self.room, sender=self.owner, text='Ответ')
        self.client.force_login(self.customer)
        response = self.client.post(f'/api/chat/rooms/{self.room.pk}/read?last_message_id={message.pk}', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'updated': 1})
        history = self.client.get(f'/api/chat/rooms/{self.room.pk}/messages', secure=True).json()
        self.assertEqual(history['read_positions'], {'customer': message.position, 'seller': 0})
        self.assertNotIn('read_at', history['results'][0])
        self.assertNotIn('read_receipts', history['results'][0])
