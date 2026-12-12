"""Единый WebSocket consumer для сообщений, typing и presence чатов"""

import asyncio

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer


TYPING_TIMEOUT_SECONDS = 5


class ChatConsumer(AsyncJsonWebsocketConsumer):
    """Одно WebSocket-подключение пользователя для всех realtime-событий чата"""

    async def connect(self) -> None:
        user = self.scope.get('user')
        if user is None or not user.is_authenticated:
            await self.close(code=4001)
            return

        self.user = user
        self.user_id = user.pk
        self.user_name = user.get_full_name() or user.username
        self.user_group_name = f'chat.user.{user.pk}'
        self.typing_room_id: int | None = None
        self.typing_recipient_ids: set[int] = set()
        self.typing_timeout_task: asyncio.Task | None = None
        await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        await self.accept()

        # ponytail: контакты фиксируются на срок соединения; пересчитывать при live-изменении состава комнат
        self.contact_ids = await self._get_contact_ids()
        await self._send_presence_to_contacts(is_online=True)
        await self._request_presence_snapshot()

    async def disconnect(self, code: int) -> None:
        await self._stop_typing()
        await self._send_presence_to_contacts(is_online=False)
        user_group_name = getattr(self, 'user_group_name', None)
        if user_group_name:
            await self.channel_layer.group_discard(user_group_name, self.channel_name)

    async def receive_json(self, content: dict, **kwargs) -> None:
        """Принимает только typing.start и typing.stop с room_id"""

        if not isinstance(content, dict) or set(content) != {'type', 'room_id'}:
            await self._send_error('invalid_payload', 'Ожидаются только поля type и room_id')
            return

        event_type = content['type']
        room_id = content['room_id']
        if type(room_id) is not int or room_id <= 0:
            await self._send_error('invalid_payload', 'room_id должен быть положительным целым числом')
            return
        if event_type not in {'typing.start', 'typing.stop'}:
            await self._send_error('unsupported_event', 'Поддерживаются только typing.start и typing.stop', room_id)
            return

        if event_type == 'typing.start':
            await self._start_typing(room_id)
        elif self.typing_room_id == room_id:
            await self._stop_typing()

    async def _start_typing(self, room_id: int) -> None:
        recipient_ids = await self._get_typing_recipient_ids(room_id)
        if recipient_ids is None:
            await self._stop_typing()
            await self._send_error('room_unavailable', 'Комната не найдена или недоступна', room_id)
            return
        if self.typing_room_id == room_id:
            if self.typing_recipient_ids != recipient_ids:
                await self._stop_typing()
            else:
                self._schedule_typing_timeout(room_id)
                return

        await self._stop_typing()
        self.typing_room_id = room_id
        self.typing_recipient_ids = recipient_ids
        await self._send_to_users(recipient_ids, self._typing_event(room_id=room_id, is_typing=True))
        self._schedule_typing_timeout(room_id)

    async def _stop_typing(self) -> None:
        timeout_task = getattr(self, 'typing_timeout_task', None)
        if timeout_task is not None and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        self.typing_timeout_task = None

        room_id = getattr(self, 'typing_room_id', None)
        recipient_ids = getattr(self, 'typing_recipient_ids', set())
        if room_id is None:
            return

        await self._send_to_users(recipient_ids, self._typing_event(room_id=room_id, is_typing=False))
        self.typing_room_id = None
        self.typing_recipient_ids = set()

    def _schedule_typing_timeout(self, room_id: int) -> None:
        if self.typing_timeout_task is not None:
            self.typing_timeout_task.cancel()
        self.typing_timeout_task = asyncio.create_task(self._stop_typing_after_timeout(room_id))

    async def _stop_typing_after_timeout(self, room_id: int) -> None:
        try:
            await asyncio.sleep(TYPING_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        if self.typing_room_id == room_id:
            await self._stop_typing()

    async def _send_presence_to_contacts(self, *, is_online: bool) -> None:
        contact_ids = getattr(self, 'contact_ids', set())
        if contact_ids:
            await self._send_to_users(contact_ids, self._presence_event(is_online=is_online))

    async def _request_presence_snapshot(self) -> None:
        event = {
            'type': 'chat.presence.query',
            'requester_channel': self.channel_name,
            'requester_user_id': self.user_id,
        }
        await self._send_to_users(self.contact_ids, event)

    async def _send_to_users(self, user_ids: set[int], event: dict) -> None:
        if not user_ids:
            return
        await asyncio.gather(*(self.channel_layer.group_send(f'chat.user.{user_id}', event) for user_id in user_ids))

    def _typing_event(self, *, room_id: int, is_typing: bool) -> dict:
        return {
            'type': 'chat.typing',
            'room_id': room_id,
            'user_id': self.user_id,
            'user_name': self.user_name,
            'connection_id': self.channel_name,
            'is_typing': is_typing,
        }

    def _presence_event(self, *, is_online: bool) -> dict:
        return {
            'type': 'chat.presence',
            'user_id': self.user_id,
            'user_name': self.user_name,
            'connection_id': self.channel_name,
            'is_online': is_online,
        }

    async def _send_error(self, code: str, message: str, room_id: int | None = None) -> None:
        payload = {'type': 'chat.error', 'code': code, 'message': message}
        if room_id is not None:
            payload['room_id'] = room_id
        await self.send_json(payload)

    async def chat_notification(self, event: dict) -> None:
        await self.send_json({**event, 'type': 'chat.message'})

    async def chat_typing(self, event: dict) -> None:
        await self.send_json({**event, 'type': 'chat.typing'})

    async def chat_room_deleted(self, event: dict) -> None:
        if self.typing_room_id == event['room_id']:
            await self._stop_typing()
        await self.send_json(event)

    async def chat_room_read(self, event: dict) -> None:
        await self.send_json(event)

    async def chat_presence(self, event: dict) -> None:
        await self.send_json({**event, 'type': 'chat.presence'})

    async def chat_presence_query(self, event: dict) -> None:
        if event['requester_user_id'] == self.user_id:
            return
        await self.channel_layer.send(event['requester_channel'], self._presence_event(is_online=True))

    @database_sync_to_async
    def _get_contact_ids(self) -> set[int]:
        from .services import get_chat_contact_ids

        return get_chat_contact_ids(self.user)

    @database_sync_to_async
    def _get_typing_recipient_ids(self, room_id: int) -> set[int] | None:
        from .services import get_typing_recipient_ids

        return get_typing_recipient_ids(user=self.user, room_id=room_id)
