"""
Middleware de protección CSRF por origen.

Segunda capa además de `SameSite=Lax` en la cookie: toda request mutante
(POST, PUT, PATCH, DELETE) tiene que traer un header `Origin` (o, si falta,
`Referer`) cuyo origen coincida exactamente con `APP_ALLOWED_ORIGIN`. Los
navegadores lo mandan siempre en un POST, y un sitio externo no puede
falsificarlo. Los clientes fuera del navegador (curl, scripts) tienen que
mandar `Origin` explícitamente.

Está escrito como middleware ASGI puro (no `BaseHTTPMiddleware`) para no
interferir con las respuestas en streaming (SSE).
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def _origin_of(url: str) -> str | None:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def request_origin(headers: dict[str, str]) -> str | None:
    """Origen declarado por la request: `Origin`, o el origen de `Referer`."""
    origin = headers.get("origin")
    if origin and origin != "null":
        return origin.rstrip("/")
    referer = headers.get("referer")
    return _origin_of(referer) if referer else None


class OriginCheckMiddleware:
    def __init__(self, app: ASGIApp, allowed_origin: str) -> None:
        self.app = app
        self.allowed_origin = allowed_origin.rstrip("/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = {key.decode("latin-1"): value.decode("latin-1") for key, value in scope["headers"]}
        if request_origin(headers) == self.allowed_origin:
            await self.app(scope, receive, send)
            return

        body = json.dumps({"detail": "Origen de la request no permitido (protección CSRF)"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body})
