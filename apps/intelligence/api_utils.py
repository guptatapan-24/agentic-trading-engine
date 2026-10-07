"""Shared helpers for intelligence endpoints (R7). Views are NOT csrf_exempt and are staff-only."""
from functools import wraps

from apps.core.views import response


def is_staff(request):
    user = getattr(request, "user", None)
    return bool(user and user.is_authenticated and user.is_active and user.is_staff)


def staff_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if not (user and user.is_authenticated):
            return response(status=401, error={"code": "AUTHENTICATION_REQUIRED",
                                               "message": "Sign in as a staff user", "details": {}})
        if not is_staff(request):
            return response(status=403, error={"code": "ADMIN_REQUIRED",
                                               "message": "A staff administrator account is required", "details": {}})
        return view(request, *args, **kwargs)

    return wrapper


def error(status, code, message, details=None):
    return response(status=status, error={"code": code, "message": message, "details": details or {}})
