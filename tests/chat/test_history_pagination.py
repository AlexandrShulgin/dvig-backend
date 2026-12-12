from django.db import connection
from django.utils import timezone
from django.test.utils import CaptureQueriesContext

from chat.models import ChatMessage
from tests.chat.test_app import ChatTestBase, make_message


class HistoryPaginationTests(ChatTestBase):
    def setUp(self):
        super().setUp()
        self.room = self.make_room()
        self.client.force_login(self.customer)

    def page(self, **params):
        response = self.client.get(f'/api/chat/rooms/{self.room.pk}/messages', params, secure=True)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_mixed_history_has_no_gaps_with_equal_timestamps(self):
        messages = []
        for i in range(3):
            messages.append(make_message(room=self.room, sender=self.owner, text=str(i)))
            messages.append(make_message(room=self.room, kind='system', message_type='info', text='Система'))
        ChatMessage.objects.filter(room=self.room).update(created_at=timezone.now())
        seen = []
        params = {'limit': 2}
        for _ in range(4):
            page = self.page(**params)
            seen = [m['id'] for m in page['results']] + seen
            if not page['has_next']:
                break
            params['before_id'] = page['next_before_id']
        self.assertEqual(seen, [m.pk for m in messages])
        self.assertEqual(page['read_positions'], {'customer': 0, 'seller': 0})

    def test_system_only_history_and_exact_page_size(self):
        messages = [make_message(room=self.room, kind='system', message_type='info', text=str(i)) for i in range(3)]
        first = self.page(limit=2)
        self.assertTrue(first['has_next'])
        second = self.page(limit=2, before_id=first['next_before_id'])
        self.assertEqual([m['id'] for m in second['results']], [messages[0].pk])
        self.assertFalse(second['has_next'])
        self.assertIsNone(second['next_before_id'])
        self.assertFalse(self.page(limit=3)['has_next'])

    def test_foreign_cursor_is_rejected(self):
        other_room = self.make_room(customer=self.other_user)
        message = make_message(room=other_room, sender=self.owner, text='Чужое')
        response = self.client.get(f'/api/chat/rooms/{self.room.pk}/messages', {'before_id': message.pk}, secure=True)
        self.assertEqual(response.status_code, 400)

    def test_query_count_does_not_grow_with_history(self):
        make_message(room=self.room, sender=self.owner, text='Ответ')
        self.page()
        with CaptureQueriesContext(connection) as first:
            self.page()
        for i in range(15):
            make_message(room=self.room, sender=self.owner, text=str(i))
        with CaptureQueriesContext(connection) as many:
            self.page()
        self.assertEqual(len(many), len(first))

    def test_system_message_is_last_message_in_room_list(self):
        make_message(room=self.room, sender=self.owner, text='Ответ')
        last = make_message(room=self.room, kind='system', message_type='warn', text='Изменился статус заказа')
        response = self.client.get('/api/chat/rooms', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]['last_message']['id'], last.pk)

    def test_reply_to_system_message_is_rejected(self):
        system = make_message(room=self.room, kind='system', message_type='info', text='Система')
        from chat import services

        with self.assertRaises(ValueError):
            services.send_message(room=self.room, sender=self.customer, text='Ответ', reply_to_id=system.pk)
