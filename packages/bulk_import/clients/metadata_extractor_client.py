"""
Respuesta del extractor de metadatos de PDFs (endpoint `/upload` del orquestador).

El extractor responde `{"success": bool, "data": {...}, "error": {"code", "message"}}` y
propaga como status HTTP el código del servicio interno que falló. Acá se separan los
casos para que `PDFIngest` los trate distinto (H9, D-A1/D-A2 del plan de cierre):

  - `401`/`403` y status transitorios (`408`, `429`, `502`, `503`, `504`): se lanza
    `httpx.HTTPStatusError` (`raise_for_status`). Lo transitorio se reintenta por PDF; las
    credenciales escapan del nodo y son fatales.
  - Cualquier otro rechazo, un JSON inválido o una respuesta sin `data`: el problema es
    ese PDF → `MetadataExtractorError`, que lo manda a la cuarentena.
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

from packages.bulk_import.errors.transient import TRANSIENT_HTTP_STATUSES

_AUTH_STATUSES = frozenset({401, 403})


class MetadataExtractorError(Exception):
    """El extractor no pudo extraer los metadatos de un PDF puntual."""

    def __init__(self, message: str, http_status: Optional[int] = None) -> None:
        self.message = message
        self.http_status = http_status
        super().__init__(f"HTTP {http_status}: {message}" if http_status else message)


def _error_message(response: httpx.Response) -> str:
    """El `error.message` del body del extractor, o el texto de la respuesta."""
    try:
        body = response.json()
    except ValueError:
        return response.text or response.reason_phrase
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    return response.text or response.reason_phrase


def parse_extractor_response(response: httpx.Response) -> dict[str, Any]:
    """
    Devuelve el campo `data` de una respuesta exitosa del extractor.

    Raises:
        httpx.HTTPStatusError: credenciales rechazadas o status transitorio.
        MetadataExtractorError: el extractor no pudo procesar ese PDF.
    """
    status = response.status_code
    if status in _AUTH_STATUSES or status in TRANSIENT_HTTP_STATUSES:
        response.raise_for_status()
    if status != 200:
        raise MetadataExtractorError(_error_message(response), status)
    try:
        body = response.json()
    except ValueError as exc:
        raise MetadataExtractorError(f"la respuesta no es JSON: {exc}", status) from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise MetadataExtractorError(f"la respuesta no trae metadatos ('data'): {_error_message(response)}", status)
    return data
