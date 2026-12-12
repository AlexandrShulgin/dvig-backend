from datetime import timedelta

from django.utils import timezone
from django.db.models import Q
from django.contrib.auth import get_user_model


User = get_user_model()
LAST_ACTIVITY_UPDATE_INTERVAL = timedelta(minutes=5)


class LastActivityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.excluded_paths = ['/static/', '/media/']

    def __call__(self, request):
        response = self.get_response(request)

        if any(request.path.startswith(path) for path in self.excluded_paths):
            return response

        user = getattr(request, 'user', None)
        if user and user.is_authenticated:
            now = timezone.now()
            User.objects.filter(pk=user.pk).filter(
                Q(last_activity__isnull=True) | Q(last_activity__lt=now - LAST_ACTIVITY_UPDATE_INTERVAL)
            ).update(last_activity=now)

        return response
