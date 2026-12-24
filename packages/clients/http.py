"""
Traducción del protocolo HTTP a las excepciones de `packages.clients.errors` (spec 018, D3).

Los clientes HTTP de este paquete no dejan escapar status ni errores de red: los convierten acá,
en un solo lugar, a una excepción con significado de negocio.

| Lo que pasa                                            | Excepción            |
|--------------------------------------------------------|----------------------|
| `httpx.TimeoutException`                               | `ServiceTimeout`     |
| `httpx.NetworkError`, `httpx.RemoteProtocolError`      | `ServiceUnavailable` |
| otro `httpx.TransportError`                            | sin envolver         |
| 401, 403                                               | `AuthRejected`       |
| 408, 429, 502, 503, 504                                | `ServiceUnavailable` |
| 404 de una ruta fija (sin `job_id`), 405               | `ProtocolMismatch`   |
| 404 de un job o de su resultado (con `job_id`)         | `ResourceNotFound`   |
| 400 y cualquier otro 4XX                               | `RequestRejected`    |
| cualquier otra respuesta que no es un éxito (500, …)   | `ServiceFailed`      |

Un `httpx.TransportError` que no es de red (por ejemplo, un esquema de URL no soportado) no se
envuelve: es un error de configuración que no se arregla esperando, y tiene que romper la
ejecución para que se corrija.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional

import httpx

from packages.clients.errors import (
    AuthRejected,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceError,
    ServiceFailed,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.clients.transient import TRANSIENT_HTTP_STATUSES

_AUTH_STATUSES = frozenset({401, 403})


def error_for_response(
    service: str, response: httpx.Response, message: str, *, job_id: Optional[int] = None,
) -> ServiceError:
    """
    Excepción para una respuesta que no es un éxito.

    Args:
        service: servicio que respondió (`ServiceError.service`).
        message: qué se estaba haciendo, en español (p. ej. "Error al enviar el job de crosswalk").
            Se le agregan el status y el texto de la respuesta.
        job_id:  id del job consultado, si el pedido era sobre un job. Distingue un 404 del job
            (`ResourceNotFound`) de un 404 de una ruta fija (`ProtocolMismatch`).
    """
    status = response.status_code
    text = response.text
    full_message = f"{message}: HTTP {status} — {text}"
    attrs: dict[str, Any] = {"http_status": status, "job_id": job_id, "detail": text}

    if status in _AUTH_STATUSES:
        return AuthRejected(service, full_message, **attrs)
    if status in TRANSIENT_HTTP_STATUSES:
        return ServiceUnavailable(service, full_message, **attrs)
    if status == 404:
        if job_id is not None:
            return ResourceNotFound(service, full_message, **attrs)
        return ProtocolMismatch(service, full_message, **attrs)
    if status == 405:
        return ProtocolMismatch(service, full_message, **attrs)
    if 400 <= status < 500:
        return RequestRejected(service, full_message, **attrs)
    return ServiceFailed(service, full_message, **attrs)


def transport_error(service: str, label: str, exc: httpx.TransportError) -> Optional[ServiceError]:
    """
    Excepción para un error de red de `httpx`, o None si no es de red (se propaga sin envolver).

    Args:
        label: nombre del servicio para el mensaje (p. ej. "el deduplicador").
    """
    if isinstance(exc, httpx.TimeoutException):
        return ServiceTimeout(service, f"{label} no respondió a tiempo: {exc!r}", detail=str(exc))
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return ServiceUnavailable(service, f"No se pudo conectar con {label}: {exc!r}", detail=str(exc))
    return None


@contextmanager
def network_errors(service: str, label: str) -> Iterator[None]:
    """
    Traduce los errores de red de `httpx` del bloque (`transport_error`).

    Se usa alrededor de cada llamada de la sesión (`async with` no hace falta: el `await` va adentro
    del `with`). No mira el status: el llamador decide qué respuestas son un éxito y usa
    `error_for_response` para las demás.
    """
    try:
        yield
    except httpx.TransportError as exc:
        error = transport_error(service, label, exc)
        if error is None:
            raise
        raise error from exc
