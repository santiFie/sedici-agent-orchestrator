"""
Utilidades de request compartidas por la API JSON y las páginas web.

La autenticación en sí vive en `packages.platform.auth.dependencies`
(`get_current_user`, `require_permission`); acá solo hay lo que depende de
HTTP: la cookie de sesión, la IP del cliente y el throttle del login.
"""

from __future__ import annotations

from functools import lru_cache

from fastapi import Request, Response

from packages.platform.auth.throttle import LoginThrottle
from packages.platform.config import get_settings


def client_ip(request: Request) -> str | None:
    """IP del cliente. Detrás de Caddy, uvicorn la toma de X-Forwarded-For (--proxy-headers)."""
    return request.client.host if request.client else None


def wants_html(request: Request) -> bool:
    """True para navegación del navegador (páginas), False para la API JSON."""
    if request.url.path.startswith("/api/") or request.url.path == "/api":
        return False
    return "text/html" in request.headers.get("accept", "") or "hx-request" in request.headers


def set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(get_settings().session_cookie_name, path="/")


@lru_cache
def get_login_throttle() -> LoginThrottle:
    settings = get_settings()
    return LoginThrottle(
        max_attempts_per_ip_per_minute=settings.login_max_attempts_per_ip_per_minute,
        lockout_threshold=settings.login_lockout_threshold,
        lockout_base_seconds=settings.login_lockout_base_seconds,
    )
