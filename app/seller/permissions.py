from enum import StrEnum

from django.db.models import Q
from django.core.exceptions import PermissionDenied

from common.choices import BaseTextChoices


class SellerMembershipStatusChoices(BaseTextChoices):
    """Статусы доступа пользователя к продавцу"""

    ACTIVE = 'active', 'Активен'
    INVITED = 'invited', 'Приглашён'
    SUSPENDED = 'suspended', 'Отключён'


class SellerRoleChoices(BaseTextChoices):
    """Базовые роли сотрудников продавца"""

    OWNER = 'owner', 'Владелец'
    ADMIN = 'admin', 'Администратор'
    CATALOG = 'catalog', 'Каталог'
    STOCK = 'stock', 'Склад'
    ORDERS = 'orders', 'Заказы'
    ACCOUNTANT = 'accountant', 'Бухгалтер'
    VIEWER = 'viewer', 'Просмотр'


class SellerPermission(StrEnum):
    """Единый список объектных прав продавца"""

    SELLER_VIEW = 'seller.view'
    SELLER_UPDATE = 'seller.update'

    MEMBERS_VIEW = 'members.view'
    MEMBERS_MANAGE = 'members.manage'

    CATALOG_VIEW = 'catalog.view'
    CATALOG_MANAGE = 'catalog.manage'

    STOCK_VIEW = 'stock.view'
    STOCK_MANAGE = 'stock.manage'

    ORDERS_VIEW = 'orders.view'
    ORDERS_CONFIRM = 'orders.confirm'
    ORDERS_REJECT = 'orders.reject'
    ORDERS_CANCEL = 'orders.cancel'

    FINANCE_VIEW = 'finance.view'
    DOCUMENTS_VIEW = 'documents.view'


ALL_SELLER_PERMISSIONS: frozenset[str] = frozenset(permission.value for permission in SellerPermission)
SELLER_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    SellerRoleChoices.OWNER: frozenset({'*'}),
    SellerRoleChoices.ADMIN: frozenset(
        {
            SellerPermission.SELLER_VIEW,
            SellerPermission.SELLER_UPDATE,
            SellerPermission.MEMBERS_VIEW,
            SellerPermission.MEMBERS_MANAGE,
            SellerPermission.CATALOG_VIEW,
            SellerPermission.CATALOG_MANAGE,
            SellerPermission.STOCK_VIEW,
            SellerPermission.STOCK_MANAGE,
            SellerPermission.ORDERS_VIEW,
            SellerPermission.ORDERS_CONFIRM,
            SellerPermission.ORDERS_REJECT,
            SellerPermission.ORDERS_CANCEL,
            SellerPermission.FINANCE_VIEW,
            SellerPermission.DOCUMENTS_VIEW,
        }
    ),
    SellerRoleChoices.CATALOG: frozenset(
        {
            SellerPermission.SELLER_VIEW,
            SellerPermission.CATALOG_VIEW,
            SellerPermission.CATALOG_MANAGE,
        }
    ),
    SellerRoleChoices.STOCK: frozenset(
        {
            SellerPermission.SELLER_VIEW,
            SellerPermission.STOCK_VIEW,
            SellerPermission.STOCK_MANAGE,
        }
    ),
    SellerRoleChoices.ORDERS: frozenset(
        {
            SellerPermission.SELLER_VIEW,
            SellerPermission.ORDERS_VIEW,
            SellerPermission.ORDERS_CONFIRM,
            SellerPermission.ORDERS_REJECT,
        }
    ),
    SellerRoleChoices.ACCOUNTANT: frozenset(
        {
            SellerPermission.SELLER_VIEW,
            SellerPermission.ORDERS_VIEW,
            SellerPermission.FINANCE_VIEW,
            SellerPermission.DOCUMENTS_VIEW,
        }
    ),
    SellerRoleChoices.VIEWER: frozenset(
        {
            SellerPermission.SELLER_VIEW,
        }
    ),
}


def normalize_seller_permission(permission: SellerPermission | str) -> str:
    """Приводит право к строковому значению enum"""

    return permission.value if isinstance(permission, SellerPermission) else str(permission)


def get_invalid_seller_permissions(permissions: list[str] | set[str] | tuple[str, ...]) -> set[str]:
    """Находит неизвестные права в кастомных override"""

    return {normalize_seller_permission(permission) for permission in permissions} - ALL_SELLER_PERMISSIONS


def get_membership_permissions(membership) -> set[str]:
    """Возвращает итоговые права membership с учётом override"""

    role_permissions = SELLER_ROLE_PERMISSIONS.get(membership.role, frozenset())
    if '*' in role_permissions:
        return set(ALL_SELLER_PERMISSIONS)

    permissions = {normalize_seller_permission(permission) for permission in role_permissions}
    permissions |= set(membership.extra_permissions or [])
    permissions -= set(membership.denied_permissions or [])

    return permissions


def has_membership_permission(membership, permission: SellerPermission | str) -> bool:
    """Проверяет право внутри уже найденного membership"""

    return normalize_seller_permission(permission) in get_membership_permissions(membership)


def get_user_sellers(user):
    """Возвращает продавцов, доступных пользователю"""

    from seller.models import Seller

    if not getattr(user, 'is_authenticated', False):
        return Seller.objects.none()

    if user.is_superuser:
        return Seller.objects.filter(is_active=True)

    return (
        Seller.objects.filter(
            Q(owner=user)
            | Q(
                memberships__user=user,
                memberships__status=SellerMembershipStatusChoices.ACTIVE,
                memberships__is_active=True,
            ),
            is_active=True,
        )
        .select_related('owner')
        .distinct()
    )


def has_seller_permission(user, seller, permission: SellerPermission | str) -> bool:
    """Проверяет объектное право пользователя на конкретного продавца"""

    if not getattr(user, 'is_authenticated', False):
        return False

    if user.is_superuser or seller.owner_id == user.id:
        return True

    from seller.models import SellerMembership

    membership = SellerMembership.objects.filter(
        seller=seller,
        user=user,
        status=SellerMembershipStatusChoices.ACTIVE,
        is_active=True,
    ).first()

    return bool(membership and has_membership_permission(membership, permission))


def require_seller_permission(user, seller, permission: SellerPermission | str) -> None:
    """Выбрасывает 403, если у пользователя нет права"""

    if not has_seller_permission(user=user, seller=seller, permission=permission):
        raise PermissionDenied('Недостаточно прав для продавца')
