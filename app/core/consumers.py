from channels.generic.websocket import AsyncWebsocketConsumer


class WebSocketHealthConsumer(AsyncWebsocketConsumer):
    async def connect(self) -> None:
        await self.accept()

    async def receive(self, text_data=None, bytes_data=None) -> None:
        if text_data == 'ping':
            await self.send(text_data='pong')
            return

        await self.send(text_data='ok')
