"""
Qué excepciones son transitorias (nivel 0 del escalamiento, D8 de H4).

`is_transient` es el `retry_on` de la `RetryPolicy` de los nodos que llaman a servicios
externos y del reintento de los enriquecedores. Reemplaza al `default_retry_on` de LangGraph,
que no reintenta `requests.ConnectionError` ni `requests.Timeout`.

Solo es transitorio lo que puede resolverse esperando: la conexión, un timeout de red o un
status HTTP de sobrecarga o de gateway. Un 500 no entra: el servicio respondió y falló, y
repetir el mismo pedido suele dar el mismo error.

Se reconocen:
  - las excepciones de `packages.clients.errors`, por su marca `transient`;
  - los errores de `requests`, `httpx` y `urllib3`/`minio`, que los clientes ven antes de
    traducirlos (por ejemplo, para reintentar adentro del cliente).

El grafo usa este criterio a través de `packages.bulk_import.errors.transient`, que además
reconoce `JwtRestClientError` mientras esa clase siga en el pipeline (hasta la spec 018).
"""

from __future__ import annotations

import httpx
import requests
import urllib3.exceptions
from minio.error import S3Error, ServerError

from packages.clients.errors import ServiceError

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
    if isinstance(exc, ServiceError):
        return exc.transient
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, MINIO_NETWORK_ERRORS):
        return True
    if isinstance(exc, S3Error):
        return exc.code in _MINIO_OVERLOADED_CODES
    if isinstance(exc, ServerError):
        return exc.status_code in TRANSIENT_HTTP_STATUSES
    return False
