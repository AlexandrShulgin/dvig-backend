from django.urls import path

from .consumers import WebSocketHealthConsumer


websocket_urlpatterns = [
    path('ws/health/', WebSocketHealthConsumer.as_asgi()),  # type: ignore[arg-type]
]
