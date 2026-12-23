"""
Qué excepciones son transitorias para el grafo (nivel 0 del escalamiento, D8).

`is_transient` es el `retry_on` de la `RetryPolicy` de los nodos que llaman a
servicios externos. El criterio vive en `packages.clients.transient` (spec 017):
solo es transitorio lo que puede resolverse esperando, y un 500 no entra.

Este módulo es el adaptador del grafo. Al criterio de `packages.clients` le suma
`JwtRestClientError`, que todavía vive en el pipeline y no puede importarse desde
`packages.clients` (spec 018). Reexporta `TRANSIENT_HTTP_STATUSES` y
`MINIO_NETWORK_ERRORS` para que sus importadores no cambien.

`NodeTimeoutError` (vence el `TimeoutPolicy` del nodo) **no** es transitorio a
propósito: el nodo ya esperó todo su plazo, y repetirlo enseguida esperaría otro
igual. En `Deduplicate`, además, vencer el plazo cancela el job. El clasificador
del nodo lo traduce a su code de timeout y el escalamiento decide cómo seguir.
"""

from __future__ import annotations

import httpx

from packages.bulk_import.clients.base_client import JwtRestClientError
from packages.clients.transient import MINIO_NETWORK_ERRORS, TRANSIENT_HTTP_STATUSES
from packages.clients.transient import is_transient as _client_is_transient

__all__ = ["MINIO_NETWORK_ERRORS", "TRANSIENT_HTTP_STATUSES", "is_pdf_transient", "is_transient"]


def is_transient(exc: BaseException) -> bool:
    """True si conviene reintentar la operación que lanzó `exc`."""
    if isinstance(exc, JwtRestClientError):
        return exc.http_status in TRANSIENT_HTTP_STATUSES
    return _client_is_transient(exc)


def is_pdf_transient(exc: BaseException) -> bool:
    """
    `retry_on` del reintento por PDF de `PDFIngest` (D-A1).

    Igual que `is_transient`, salvo el timeout de lectura o de escritura del extractor (D-A2): el
    extractor procesa un PDF por vez, y si uno agota los 120 s el problema suele ser ese PDF.
    Reintentarlo trabaría el lote; va a la cuarentena como `PDF_EXTRACTION_TIMEOUT`.
    """
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout)):
        return False
    return is_transient(exc)
