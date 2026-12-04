"""
Qué excepciones son transitorias (nivel 0 del escalamiento, D8).

`is_transient` es el `retry_on` de la `RetryPolicy` de los nodos que llaman a
servicios externos. Reemplaza al `default_retry_on` de LangGraph, que no
reintenta `requests.ConnectionError` ni `requests.Timeout` y sí reintenta
cualquier `JwtRestClientError`, aunque el problema sean los datos (§7 del plan).

Solo es transitorio lo que puede resolverse esperando: la conexión, un timeout
de red o un status HTTP de sobrecarga o de gateway. Un 500 no entra: el servicio
respondió y falló, y repetir el mismo pedido suele dar el mismo error.
"""

from __future__ import annotations

import requests

from core.clients.base_client import JwtRestClientError

TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({408, 429, 502, 503, 504})


def is_transient(exc: BaseException) -> bool:
    """True si conviene reintentar la operación que lanzó `exc`."""
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code in TRANSIENT_HTTP_STATUSES
    if isinstance(exc, JwtRestClientError):
        return exc.http_status in TRANSIENT_HTTP_STATUSES
    return False
