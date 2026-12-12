import os

from django.core.asgi import get_asgi_application

from channels.auth import AuthMiddlewareStack
from channels.routing import URLRouter, ProtocolTypeRouter
from channels.security.websocket import AllowedHostsOriginValidator


os.environ.setdefault(key='DJANGO_SETTINGS_MODULE', value='project.settings')

django_application = get_asgi_application()

from chat.routing import websocket_urlpatterns as chat_websocket_urlpatterns  # noqa: E402
from core.routing import websocket_urlpatterns as core_websocket_urlpatterns  # noqa: E402


application = ProtocolTypeRouter(
    {
        'http': django_application,
        'websocket': AllowedHostsOriginValidator(
            AuthMiddlewareStack(
                URLRouter(
                    [
                        *core_websocket_urlpatterns,
                        *chat_websocket_urlpatterns,
                    ]
                )
            )
        ),
    }
)
