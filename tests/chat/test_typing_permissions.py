import asyncio

from unittest.mock import patch, AsyncMock

from django.test import SimpleTestCase

from chat.consumers import ChatConsumer


class TypingPermissionTests(SimpleTestCase):
    def test_repeated_start_rechecks_access_and_stops_typing(self):
        consumer = ChatConsumer()
        consumer.user_id = 1
        consumer.user_name = 'Тест'
        consumer.channel_name = 'test-channel'
        consumer.typing_room_id = 7
        consumer.typing_recipient_ids = {2}
        consumer.typing_timeout_task = None
        with (
            patch.object(consumer, '_get_typing_recipient_ids', AsyncMock(return_value=None)) as recipients,
            patch.object(consumer, '_send_to_users', AsyncMock()) as send,
            patch.object(consumer, '_send_error', AsyncMock()) as error,
        ):
            asyncio.run(consumer._start_typing(7))
        recipients.assert_awaited_once_with(7)
        self.assertIsNone(consumer.typing_room_id)
        self.assertFalse(send.call_args.args[1]['is_typing'])
        self.assertEqual(error.call_args.args[0], 'room_unavailable')
