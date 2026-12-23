"""
Qué excepciones son transitorias (nivel 0 del escalamiento, D8).

`is_transient` es el `retry_on` de la `RetryPolicy` de los nodos que llaman a
servicios externos. Reemplaza al `default_retry_on` de LangGraph, que no
reintenta `requests.ConnectionError` ni `requests.Timeout` y sí reintenta
cualquier `JwtRestClientError`, aunque el problema sean los datos (§7 del plan).

Solo es transitorio lo que puede resolverse esperando: la conexión, un timeout
de red o un status HTTP de sobrecarga o de gateway. Un 500 no entra: el servicio
respondió y falló, y repetir el mismo pedido suele dar el mismo error.

Se reconocen los errores de `requests` (cliente de DSpace), de `httpx`
(clientes de crosswalk, deduplicador y enriquecedores) y de `urllib3`/`minio`
(SDK de MinIO).

`NodeTimeoutError` (vence el `TimeoutPolicy` del nodo) **no** es transitorio a
propósito: el nodo ya esperó todo su plazo, y repetirlo enseguida esperaría otro
igual. En `Deduplicate`, además, vencer el plazo cancela el job. El clasificador
del nodo lo traduce a su code de timeout y el escalamiento decide cómo seguir.
"""

from __future__ import annotations

import httpx
import requests
import urllib3.exceptions
from minio.error import S3Error, ServerError

from packages.bulk_import.clients.base_client import JwtRestClientError

TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({408, 429, 502, 503, 504})

# Errores de red que el SDK de MinIO deja pasar sin envolver. No se usa la base `HTTPError`:
# incluye errores de configuración (URL mal formada), que no se arreglan esperando.
MINIO_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    urllib3.exceptions.MaxRetryError,
    urllib3.exceptions.TimeoutError,
    urllib3.exceptions.ProtocolError,
)
# Codes de S3 que piden volver a intentar (equivalen a un 503)
_MINIO_OVERLOADED_CODES: frozenset[str] = frozenset({"ServiceUnavailable", "SlowDown"})


def is_transient(exc: BaseException) -> bool:
    """True si conviene reintentar la operación que lanzó `exc`."""
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, JwtRestClientError):
        return exc.http_status in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, MINIO_NETWORK_ERRORS):
        return True
    if isinstance(exc, S3Error):
        return exc.code in _MINIO_OVERLOADED_CODES
    if isinstance(exc, ServerError):
        return exc.status_code in TRANSIENT_HTTP_STATUSES
    return False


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
