"""
Qué excepciones son transitorias (nivel 0 del escalamiento, D8).

`is_transient` es el `retry_on` de la `RetryPolicy` de los nodos que llaman a
servicios externos. Reemplaza al `default_retry_on` de LangGraph, que no
reintenta `requests.ConnectionError` ni `requests.Timeout` y sí reintenta
cualquier `JwtRestClientError`, aunque el problema sean los datos (§7 del plan).

Solo es transitorio lo que puede resolverse esperando: la conexión, un timeout
de red o un status HTTP de sobrecarga o de gateway. Un 500 no entra: el servicio
respondió y falló, y repetir el mismo pedido suele dar el mismo error.

Se reconocen los errores de `requests` (cliente de DSpace) y de `httpx`
(clientes de crosswalk, deduplicador y enriquecedores).

`NodeTimeoutError` (vence el `TimeoutPolicy` del nodo) **no** es transitorio a
propósito: el nodo ya esperó todo su plazo, y repetirlo enseguida esperaría otro
igual. En `Deduplicate`, además, vencer el plazo cancela el job. El clasificador
del nodo lo traduce a su code de timeout y el escalamiento decide cómo seguir.
"""

from __future__ import annotations

import httpx
import requests

from core.clients.base_client import JwtRestClientError

TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({408, 429, 502, 503, 504})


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
    return False
