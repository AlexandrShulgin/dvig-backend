from zoneinfo import ZoneInfoNotFoundError
from contextlib import suppress

from django.conf import settings
from django.utils import timezone


class UserTimezoneMiddleware:
    """
    Активирует timezone текущего пользователя на время request
    После этого Django Admin, формы и шаблоны будут отображать aware datetime в timezone пользователя
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        """Активируем TimeZone для запроса"""

        user = getattr(request, 'user', None)
        user_timezone = None

        if user and user.is_authenticated and user.city:
            user_timezone = user.city.get_timezone()

        with timezone.override(settings.TIME_ZONE):
            with suppress(ZoneInfoNotFoundError):
                timezone.activate(user_timezone or settings.TIME_ZONE)

            return self.get_response(request)
