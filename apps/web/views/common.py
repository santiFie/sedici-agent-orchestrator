"""Utilidades compartidas por las vistas HTML."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import RedirectResponse, Response


def safe_next(next_url: str | None, default: str = "/") -> str:
    """Solo rutas locales: evita redirecciones abiertas a otros sitios (`//evil.com`)."""
    if next_url and next_url.startswith("/") and not next_url.startswith("//") and "\\" not in next_url:
        return next_url
    return default


def redirect(request: Request, url: str) -> Response:
    """
    Redirección después de un POST (patrón Post/Redirect/Get).

    Si la request vino de HTMX, se usa `HX-Redirect` (HTMX no sigue un 303
    como navegación completa); si no, un 303 normal.
    """
    if request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)
