"""
Tests de la jerarquía de excepciones de `packages.clients` y de su `is_transient` (spec 017).

Verifican el contrato que usan las specs 018–022 al extraer clientes:
  - cada excepción lleva los datos que lee el `context` del `ErrorContract`;
  - la marca `transient` decide qué reintenta la `RetryPolicy`: solo lo que se arregla esperando;
  - `is_transient` de `packages.clients` mantiene el criterio para los errores de librería, y el
    adaptador del grafo suma `JwtRestClientError` sin cambiar el resto.
"""

from __future__ import annotations

import httpx
import pytest
import requests
import urllib3.exceptions
from minio.error import S3Error

from packages.bulk_import.clients.crosswalk_client import CrosswalkApiError
from packages.bulk_import.errors.transient import is_transient as graph_is_transient
from packages.clients.errors import (
    AuthRejected,
    JobTimedOut,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceError,
    ServiceFailed,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.clients.transient import is_transient

_REQUEST = httpx.Request("GET", "http://service.test/api")


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("error", request=_REQUEST, response=httpx.Response(status, request=_REQUEST))


def _s3_error(code: str) -> S3Error:
    return S3Error(None, code, "mensaje", "recurso", "req-id", "host-id")


class TestServiceError:

    def test_keeps_structured_attributes_and_message(self):
        exc = ServiceFailed("deduplicator", "El deduplicador falló", http_status=500, job_id=7, detail="traceback")
        assert (exc.service, exc.http_status, exc.job_id, exc.detail) == ("deduplicator", 500, 7, "traceback")
        assert str(exc) == "El deduplicador falló"

    def test_optional_attributes_default_to_none(self):
        exc = AuthRejected("minio", "Credenciales ausentes")
        assert (exc.http_status, exc.job_id, exc.detail) == (None, None, None)

    def test_timeout_is_a_kind_of_unavailable(self):
        """Los servicios que no distinguen el timeout lo tratan como servicio caído (D2)."""
        assert issubclass(ServiceTimeout, ServiceUnavailable)


@pytest.mark.parametrize(
    "exc_class, expected",
    [
        (ServiceUnavailable, True),
        (ServiceTimeout, True),
        # El servicio respondió: esperar no cambia la respuesta
        (JobTimedOut, False),
        (AuthRejected, False),
        (RequestRejected, False),
        (ResourceNotFound, False),
        (ProtocolMismatch, False),
        (ServiceFailed, False),
    ],
)
def test_transient_mark_per_class(exc_class: type[ServiceError], expected: bool):
    exc = exc_class("crosswalk", "falla")
    assert is_transient(exc) is expected
    assert graph_is_transient(exc) is expected


@pytest.mark.parametrize(
    "exc, expected",
    [
        (requests.ConnectionError("sin conexión"), True),
        (httpx.ConnectTimeout("timeout", request=_REQUEST), True),
        (_http_status_error(503), True),
        (_http_status_error(500), False),
        (urllib3.exceptions.ProtocolError("conexión cortada"), True),
        (_s3_error("SlowDown"), True),
        (_s3_error("AccessDenied"), False),
        (ValueError("bug"), False),
    ],
)
def test_library_errors_keep_their_criterion(exc: BaseException, expected: bool):
    assert is_transient(exc) is expected


class TestGraphAdapter:
    """`packages.bulk_import.errors.transient` suma `JwtRestClientError` hasta la spec 018 (D3)."""

    @pytest.mark.parametrize("status, expected", [(503, True), (429, True), (500, False), (None, False)])
    def test_jwt_client_errors_are_recognized(self, status, expected):
        exc = CrosswalkApiError("falla", http_status=status)
        assert graph_is_transient(exc) is expected

    def test_clients_package_does_not_know_jwt_client_errors(self):
        """`packages.clients` no importa el pipeline: sin el adaptador, esa excepción no se reintenta."""
        assert is_transient(CrosswalkApiError("falla", http_status=503)) is False
