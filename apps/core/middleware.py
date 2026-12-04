from __future__ import annotations

import logging

from django.conf import settings
from django.http import JsonResponse

logger = logging.getLogger(__name__)


def _api_prefixes():
    prefixes = {"/api/v1"}
    app_base_path = settings.APP_BASE_PATH.rstrip("/")
    if app_base_path:
        prefixes.add(f"{app_base_path}/api/v1")
    return prefixes


class ApiLoginRequiredMiddleware:
    """
    Every /api/v1/ request needs a logged-in account (any active user),
    except the login/sign-up endpoints under /api/v1/auth/ and the Zerodha
    login callback: Kite redirects the browser there top-level, and the
    callback is authenticated by its signed, short-lived `state` (issued only
    to a logged-in user by broker-sessions/<uuid>/zerodha/login-url/).

    Paths outside /api/v1 (/healthz used by the container health check,
    /readyz, /metrics, the root page) are not touched. Workers, schedulers
    and the strategy engine call Python directly and never pass through
    here. Switch off with API_LOGIN_REQUIRED=false.
    """

    PUBLIC_API_PATHS = ("auth/",)
    PUBLIC_API_EXACT_PATHS = frozenset({"broker/zerodha/callback/"})

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, "API_LOGIN_REQUIRED", False) and request.method != "OPTIONS":
            relative = self._api_relative_path(request.path_info)
            if (
                relative is not None
                and not relative.startswith(self.PUBLIC_API_PATHS)
                and relative not in self.PUBLIC_API_EXACT_PATHS
                and not (getattr(request, "user", None) and request.user.is_authenticated)
            ):
                return JsonResponse(
                    {
                        "ok": False,
                        "data": None,
                        "error": {
                            "code": "AUTHENTICATION_REQUIRED",
                            "message": "Log in to Finflock Trading Station to continue",
                            "details": {},
                        },
                        "meta": {},
                    },
                    status=401,
                )
        return self.get_response(request)

    @staticmethod
    def _api_relative_path(path_info):
        for prefix in _api_prefixes():
            if path_info == prefix or path_info == f"{prefix}/":
                return ""
            if path_info.startswith(f"{prefix}/"):
                return path_info[len(prefix) + 1:]
        return None


class ApiSlashCompatibilityMiddleware:
    """
    Internally map slashless API paths to Django's existing
    trailing-slash URL patterns.

    QCH canonicalizes external URLs by removing their trailing slash.
    This middleware avoids another HTTP redirect and preserves request
    methods and bodies for POST, PATCH and DELETE requests.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path_info = request.path_info

        api_prefixes = {"/api/v1"}

        app_base_path = settings.APP_BASE_PATH.rstrip("/")

        if app_base_path:
            api_prefixes.add(
                f"{app_base_path}/api/v1"
            )

        is_api_path = any(
            path_info == prefix
            or path_info.startswith(f"{prefix}/")
            for prefix in api_prefixes
        )

        if is_api_path and not path_info.endswith("/"):
            request.path_info = f"{path_info}/"

            if not request.path.endswith("/"):
                request.path = f"{request.path}/"

        return self.get_response(request)

class ApiExceptionMiddleware:
    """
    Answer an unhandled exception in an /api/v1/ view with the API envelope
    instead of Django's HTML error page, which the frontend can only report as
    "Backend returned an unreadable response (500)".

    A broker child that cannot be reached (for example one that QCH removed on
    a redeploy) becomes 503 BROKER_SESSION_UNAVAILABLE, a QCH failure 503
    QCH_UNAVAILABLE, and anything else 500 INTERNAL_ERROR. The exception is
    logged with its traceback; its message is not returned for the 500 case.
    Paths outside /api/v1 keep Django's default handling.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if ApiLoginRequiredMiddleware._api_relative_path(request.path_info) is None:
            return None
        from apps.broker_gateway.client import GatewayError
        from apps.broker_gateway.qch import QCHError

        if isinstance(exception, GatewayError):
            status, code, message = 503, "BROKER_SESSION_UNAVAILABLE", str(exception) or "Broker session is unavailable"
        elif isinstance(exception, QCHError):
            status, code, message = 503, "QCH_UNAVAILABLE", str(exception) or "QCH is unavailable"
        else:
            status, code, message = 500, "INTERNAL_ERROR", "The server failed to handle this request"
        logger.exception(
            "api stage=unhandled_exception method=%s path=%s code=%s",
            request.method, request.path_info, code,
        )
        return JsonResponse(
            {"ok": False, "data": None, "error": {"code": code, "message": message, "details": {}}, "meta": {}},
            status=status,
        )
