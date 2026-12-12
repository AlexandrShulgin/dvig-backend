from django.urls import reverse

from pickup.forms import CurrentPickupPointForm
from pickup.permissions import get_user_pickup_points


def pickup_point_switcher(request) -> dict:
    """Добавляет переключатель текущего ПВЗ в шапку админки"""

    resolver_match = getattr(request, 'resolver_match', None)
    if not resolver_match or resolver_match.namespace != 'admin':
        return {}

    user = getattr(request, 'user', None)
    if not user or user.is_superuser or not user.is_staff:
        return {}
    if not get_user_pickup_points(user).exists():
        return {}

    return {
        'pickup_point_switcher_form': CurrentPickupPointForm(request),
        'pickup_point_switcher_url': reverse('admin:pickup_pickuppoint_select_current'),
    }
