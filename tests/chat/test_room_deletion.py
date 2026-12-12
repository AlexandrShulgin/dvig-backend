from unittest.mock import patch, AsyncMock

from django.db import transaction

from chat import services
from chat.models import ChatRoom, ChatMessage, ChatRoomPin, ChatSupportRequest
from seller.models import SellerMembership
from tests.chat.test_app import User, ChatTestBase, make_message


class RoomDeletionTests(ChatTestBase):
    def test_delete_is_soft_and_preserves_history(self):
        room = self.make_room()
        message = make_message(room=room, sender=self.customer, text='История')
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(services.delete_room(room=room, deleted_by=self.customer))
            push.assert_not_called()
        room.refresh_from_db()
        self.assertFalse(room.is_active)
        self.assertTrue(ChatMessage.objects.filter(pk=message.pk).exists())
        push.assert_called_once_with(room_id=room.pk, recipient_ids={self.customer.pk, self.owner.pk})

    def test_repeated_delete_does_not_repeat_event(self):
        room = self.make_room()
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            services.delete_room(room=room, deleted_by=self.customer)
            self.assertFalse(services.delete_room(room=room, deleted_by=self.owner))
        push.assert_called_once()

    def test_direct_save_also_notifies_on_transition(self):
        room = self.make_room()
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            room.is_active = False
            room.save(update_fields=['is_active'])
            room.save(update_fields=['is_active'])
        push.assert_called_once()

    def test_unsaved_flag_and_initially_inactive_room_do_not_notify(self):
        room = self.make_room()
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            room.is_active = False
            room.save(update_fields=['updated_at'])
            self.make_room(is_active=False)
        room.refresh_from_db()
        self.assertTrue(room.is_active)
        push.assert_not_called()

    def test_rollback_does_not_notify_or_remove_pins(self):
        room = self.make_room()
        pin = ChatRoomPin.objects.create(room=room, user=self.customer, sort_order=0)
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            with self.assertRaisesMessage(RuntimeError, 'rollback'), transaction.atomic():
                services.delete_room(room=room, deleted_by=self.customer)
                raise RuntimeError('rollback')
        room.refresh_from_db()
        pin.refresh_from_db()
        self.assertTrue(room.is_active)
        self.assertTrue(pin.is_active)
        push.assert_not_called()

    def test_recipients_include_seller_staff_support_and_initiator(self):
        room = self.make_room()
        SellerMembership.objects.create(seller=self.seller, user=self.other_user, status='active')
        assignee = User.objects.create_user(username='assigned', phone='+79990000201', is_staff=True)
        initiator = User.objects.create_user(username='deleting-staff', phone='+79990000202', is_staff=True)
        ChatSupportRequest.objects.create(
            room=room,
            requested_by=self.customer,
            assignee=assignee,
            status='in_progress',
        )
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            services.delete_room(room=room, deleted_by=initiator)
        push.assert_called_once_with(
            room_id=room.pk,
            recipient_ids={self.customer.pk, self.owner.pk, self.other_user.pk, assignee.pk, initiator.pk},
        )

    def test_deletion_clears_all_personal_pins(self):
        room = self.make_room()
        for user in (self.customer, self.owner):
            ChatRoomPin.objects.create(room=room, user=user, sort_order=0)
        services.delete_room(room=room, deleted_by=self.owner)
        self.assertFalse(ChatRoomPin.objects.filter(room=room, is_active=True).exists())
        with self.assertRaises(PermissionError):
            services.set_room_pins(user=self.customer, room_ids=[room.pk])

    def test_deleted_room_cannot_receive_messages_or_typing(self):
        room = self.make_room()
        services.delete_room(room=room, deleted_by=self.customer)
        with self.assertRaises(PermissionError):
            services.send_message(room=room, sender=self.owner, text='Недоступно')
        self.assertIsNone(services.get_typing_recipient_ids(user=self.customer, room_id=room.pk))
        self.assertNotIn(self.owner.pk, services.get_chat_contact_ids(self.customer))

    def test_new_dialog_does_not_reactivate_deleted_room(self):
        room = self.make_room()
        services.delete_room(room=room, deleted_by=self.customer)
        replacement, created = services.get_or_create_room(customer=self.customer, seller=self.seller)
        self.assertTrue(created)
        self.assertNotEqual(replacement.pk, room.pk)
        room.refresh_from_db()
        self.assertFalse(room.is_active)

    def test_deleted_room_has_no_unread_count(self):
        room = self.make_room()
        make_message(room=room, sender=self.owner, text='Ответ')
        services.delete_room(room=room, deleted_by=self.customer)
        self.assertEqual(services.get_unread_count(room=room, user=self.customer), 0)
        self.assertEqual(services.get_unread_counts_for_rooms(room_ids=[room.pk], user=self.customer), {})

    def test_delete_api_is_idempotent_and_hides_room(self):
        room = self.make_room()
        self.client.force_login(self.customer)
        with patch('chat.services._push_room_deleted') as push, self.captureOnCommitCallbacks(execute=True):
            for _ in range(2):
                response = self.client.delete(f'/api/chat/rooms/{room.pk}', secure=True)
                self.assertEqual(response.status_code, 204)
        push.assert_called_once()
        response = self.client.get('/api/chat/rooms', secure=True)
        self.assertNotIn(room.pk, [item['id'] for item in response.json()])
        response = self.client.get(f'/api/chat/rooms/{room.pk}/messages', secure=True)
        self.assertEqual(response.status_code, 404)

    def test_outsider_cannot_delete_room(self):
        room = self.make_room()
        self.client.force_login(self.other_user)
        response = self.client.delete(f'/api/chat/rooms/{room.pk}', secure=True)
        self.assertEqual(response.status_code, 403)
        room.refresh_from_db()
        self.assertTrue(room.is_active)

    def test_anonymous_cannot_delete_room(self):
        room = self.make_room()
        response = self.client.delete(f'/api/chat/rooms/{room.pk}', secure=True)
        self.assertEqual(response.status_code, 401)
        self.assertTrue(ChatRoom.objects.get(pk=room.pk).is_active)

    def test_failed_socket_delivery_does_not_skip_other_recipient(self):
        with patch('chat.services.get_channel_layer') as get_layer, patch('chat.services.logger'):
            get_layer.return_value.group_send = AsyncMock(side_effect=[RuntimeError('channel unavailable'), None])
            services._push_room_deleted(room_id=123, recipient_ids={self.customer.pk, self.owner.pk})
        self.assertEqual(get_layer.return_value.group_send.call_count, 2)
