from enum import StrEnum

from django.db.models import Q
from django.core.exceptions import PermissionDenied

from common.choices import BaseTextChoices


CURRENT_PICKUP_POINT_SESSION_KEY = 'current_pickup_point_id'


class PickupPointMembershipStatusChoices(BaseTextChoices):
    """Статусы доступа пользователя к ПВЗ"""

    ACTIVE = 'active', 'Активен'
    INVITED = 'invited', 'Приглашён'
    SUSPENDED = 'suspended', 'Отключён'


class PickupPointRoleChoices(BaseTextChoices):
    """Базовые роли сотрудников ПВЗ"""

    OWNER = 'owner', 'Владелец'
    ADMIN = 'admin', 'Администратор'
    MANAGER = 'manager', 'Менеджер'
    VIEWER = 'viewer', 'Просмотр'


class PickupPointPermission(StrEnum):
    """Единый список объектных прав ПВЗ"""

    POINT_VIEW = 'pickup_point.view'
    POINT_UPDATE = 'pickup_point.update'

    STAFF_VIEW = 'pickup_staff.view'
    STAFF_MANAGE = 'pickup_staff.manage'

    ORDERS_VIEW = 'pickup_orders.view'
    ORDERS_RECEIVE = 'pickup_orders.receive'
    ORDERS_ISSUE = 'pickup_orders.issue'
    ORDERS_REJECT_ITEM = 'pickup_orders.reject_item'
    ORDERS_LOOKUP_OTHER_POINTS = 'pickup_orders.lookup_other_points'

    REPORTS_VIEW = 'pickup_reports.view'
    FINANCE_VIEW = 'pickup_finance.view'


ALL_PICKUP_POINT_PERMISSIONS: frozenset[str] = frozenset(permission.value for permission in PickupPointPermission)
PICKUP_POINT_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    PickupPointRoleChoices.OWNER: frozenset({'*'}),
    PickupPointRoleChoices.ADMIN: frozenset(
        {
            PickupPointPermission.POINT_VIEW,
            PickupPointPermission.POINT_UPDATE,
            PickupPointPermission.STAFF_VIEW,
            PickupPointPermission.STAFF_MANAGE,
            PickupPointPermission.ORDERS_VIEW,
            PickupPointPermission.ORDERS_RECEIVE,
            PickupPointPermission.ORDERS_ISSUE,
            PickupPointPermission.ORDERS_REJECT_ITEM,
            PickupPointPermission.ORDERS_LOOKUP_OTHER_POINTS,
            PickupPointPermission.REPORTS_VIEW,
            PickupPointPermission.FINANCE_VIEW,
        }
    ),
    PickupPointRoleChoices.MANAGER: frozenset(
        {
            PickupPointPermission.POINT_VIEW,
            PickupPointPermission.ORDERS_VIEW,
            PickupPointPermission.ORDERS_RECEIVE,
            PickupPointPermission.ORDERS_ISSUE,
            PickupPointPermission.ORDERS_REJECT_ITEM,
            PickupPointPermission.ORDERS_LOOKUP_OTHER_POINTS,
        }
    ),
    PickupPointRoleChoices.VIEWER: frozenset(
        {
            PickupPointPermission.POINT_VIEW,
            PickupPointPermission.ORDERS_VIEW,
            PickupPointPermission.ORDERS_LOOKUP_OTHER_POINTS,
        }
    ),
}


def normalize_pickup_point_permission(permission: PickupPointPermission | str) -> str:
    """Приводит право ПВЗ к строковому значению enum"""

    return permission.value if isinstance(permission, PickupPointPermission) else str(permission)


def get_invalid_pickup_point_permissions(permissions: list[str] | set[str] | tuple[str, ...]) -> set[str]:
    """Находит неизвестные права ПВЗ в кастомных override"""

    return {normalize_pickup_point_permission(permission) for permission in permissions} - ALL_PICKUP_POINT_PERMISSIONS


def get_pickup_point_membership_permissions(membership) -> set[str]:
    """Возвращает итоговые права membership ПВЗ с учётом override"""

    role_permissions = PICKUP_POINT_ROLE_PERMISSIONS.get(membership.role, frozenset())
    if '*' in role_permissions:
        return set(ALL_PICKUP_POINT_PERMISSIONS)

    permissions = {normalize_pickup_point_permission(permission) for permission in role_permissions}
    permissions |= set(membership.extra_permissions or [])
    permissions -= set(membership.denied_permissions or [])

    return permissions


def has_pickup_point_membership_permission(membership, permission: PickupPointPermission | str) -> bool:
    """Проверяет право внутри уже найденного membership ПВЗ"""

    return normalize_pickup_point_permission(permission) in get_pickup_point_membership_permissions(membership)


def get_user_pickup_points(user):
    """Возвращает сетевые ПВЗ, доступные пользователю"""

    from pickup.models import PickupPoint

    if not getattr(user, 'is_authenticated', False):
        return PickupPoint.objects.none()

    if user.is_superuser:
        return PickupPoint.objects.filter(is_active=True)

    return (
        PickupPoint.objects.filter(
            Q(owner=user)
            | Q(
                memberships__user=user,
                memberships__status=PickupPointMembershipStatusChoices.ACTIVE,
                memberships__is_active=True,
            ),
            is_active=True,
        )
        .select_related('owner', 'city')
        .distinct()
    )


def get_current_pickup_point(request):
    """Возвращает выбранный ПВЗ и восстанавливает безопасное значение по умолчанию"""

    pickup_points = get_user_pickup_points(request.user)
    session = getattr(request, 'session', {})
    pickup_point = pickup_points.filter(pk=session.get(CURRENT_PICKUP_POINT_SESSION_KEY)).first()
    if pickup_point is None:
        pickup_point = pickup_points.order_by('city__name', 'name', 'pk').first()
        if pickup_point is not None and hasattr(request, 'session'):
            session[CURRENT_PICKUP_POINT_SESSION_KEY] = pickup_point.pk
    return pickup_point


def filter_by_current_pickup_point(request, queryset, field_name: str = 'pickup_point_id'):
    """Ограничивает queryset текущим ПВЗ пользователя"""

    pickup_point = get_current_pickup_point(request)
    if pickup_point is None:
        return queryset.none()
    return queryset.filter(**{field_name: pickup_point.pk})


def has_pickup_point_permission(user, pickup_point, permission: PickupPointPermission | str) -> bool:
    """Проверяет объектное право пользователя на конкретный сетевой ПВЗ"""

    if not getattr(user, 'is_authenticated', False):
        return False

    if user.is_superuser or pickup_point.owner_id == user.id:
        return True

    from pickup.models import PickupPointMembership

    membership = PickupPointMembership.objects.filter(
        pickup_point=pickup_point,
        user=user,
        status=PickupPointMembershipStatusChoices.ACTIVE,
        is_active=True,
    ).first()

    return bool(membership and has_pickup_point_membership_permission(membership, permission))


def require_pickup_point_permission(user, pickup_point, permission: PickupPointPermission | str) -> None:
    """Выбрасывает 403, если у пользователя нет права на ПВЗ"""

    if not has_pickup_point_permission(user=user, pickup_point=pickup_point, permission=permission):
        raise PermissionDenied('Недостаточно прав для ПВЗ')
