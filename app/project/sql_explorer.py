from functools import wraps

from django.contrib import admin
from django.core.exceptions import PermissionDenied


def has_sql_explorer_access(request):
    user = request.user
    return user.is_active and user.is_staff and user.is_superuser


def sql_explorer_admin_view(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not has_sql_explorer_access(request):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return admin.site.admin_view(wrapped)
