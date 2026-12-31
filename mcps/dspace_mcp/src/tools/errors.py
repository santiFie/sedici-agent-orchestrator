"""Errores del cliente de DSpace en el formato de las respuestas de las tools."""

from __future__ import annotations

from typing import Any

from packages.clients.errors import JobTimedOut, ServiceError


def error_text(exc: ServiceError) -> str:
    """
    `503 — <cuerpo de la respuesta>` si DSpace respondió con un error. Si no hubo respuesta, o llegó una
    que no se pudo interpretar, el mensaje de la excepción.
    """
    if exc.http_status is None or exc.http_status < 400:
        return str(exc)
    return f"{exc.http_status} — {exc.detail or ''}"


def error_status(exc: ServiceError) -> str:
    """Solo el status, para las tools que no muestran el cuerpo; sin status, el mensaje."""
    if exc.http_status is None or exc.http_status < 400:
        return str(exc)
    return str(exc.http_status)


def wait_error(exc: ServiceError, operation: str, process_id: str, timeout: float) -> dict[str, Any]:
    """
    Respuesta para una falla de `wait_for_process`. `operation` es "Import" o "Export".

    Si venció el plazo sin que DSpace respondiera, el estado del proceso es `UNKNOWN`: el último
    conocido puede ser viejo, o no haberse consultado nunca.
    """
    if not isinstance(exc, JobTimedOut):
        return {"error": f"Failed to poll process status: {error_text(exc)}"}
    if isinstance(exc.__cause__, ServiceError):
        reason, status = f"DSpace is not responding ({error_text(exc.__cause__)}).", "UNKNOWN"
    else:
        reason, status = f"Process {process_id} is still {exc.detail}.", exc.detail
    return {
        "error": f"{operation} timed out after {timeout}s. {reason} Use get_process_status() to check later.",
        "process_id": process_id,
        "status": status,
    }
