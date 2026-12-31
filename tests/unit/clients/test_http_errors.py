"""
Tests de `packages/clients/http.py`: la traducción del protocolo HTTP a la jerarquía (spec 018, D3).

Es la única regla de interpretación de status y errores de red de los clientes HTTP: si una fila
cambia, cambia el code que ve el operador para todos los servicios que la usan.
"""

from __future__ import annotations

import httpx
import pytest
import requests

from packages.clients.errors import (
    AuthRejected,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceFailed,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.clients.http import error_for_response, network_errors, transport_error

_REQUEST = httpx.Request("GET", "http://backend.test/api/tool/x/")


def _response(status: int, text: str = "detalle") -> httpx.Response:
    return httpx.Response(status, text=text, request=_REQUEST)


@pytest.mark.parametrize(
    "status, job_id, expected",
    [
        (401, None, AuthRejected),
        (403, 7, AuthRejected),
        (408, None, ServiceUnavailable),
        (429, None, ServiceUnavailable),
        (502, 7, ServiceUnavailable),
        (503, None, ServiceUnavailable),
        (504, None, ServiceUnavailable),
        # La ruta fija no existe: la API no es la esperada
        (404, None, ProtocolMismatch),
        # El job o su resultado ya no está
        (404, 7, ResourceNotFound),
        (405, None, ProtocolMismatch),
        (400, None, RequestRejected),
        (409, 7, RequestRejected),
        (413, None, RequestRejected),
        (422, None, RequestRejected),
        (500, 7, ServiceFailed),
        (501, None, ServiceFailed),
    ],
)
def test_status_to_exception(status, job_id, expected):
    exc = error_for_response("deduplicator", _response(status), "Error al consultar el job", job_id=job_id)
    assert type(exc) is expected


def test_response_error_keeps_attributes_and_message():
    exc = error_for_response("crosswalk", _response(500, "Traceback ..."), "Error al enviar el job", job_id=3)
    assert (exc.service, exc.http_status, exc.job_id, exc.detail) == ("crosswalk", 500, 3, "Traceback ...")
    assert str(exc) == "Error al enviar el job: HTTP 500 — Traceback ..."


@pytest.mark.parametrize(
    "error, expected",
    [
        (httpx.ConnectTimeout("timeout", request=_REQUEST), ServiceTimeout),
        (httpx.ReadTimeout("timeout", request=_REQUEST), ServiceTimeout),
        (httpx.ConnectError("refused", request=_REQUEST), ServiceUnavailable),
        (httpx.ReadError("reset", request=_REQUEST), ServiceUnavailable),
        (httpx.RemoteProtocolError("cut", request=_REQUEST), ServiceUnavailable),
    ],
)
def test_network_errors_are_wrapped(error, expected):
    exc = transport_error("deduplicator", "el deduplicador", error)
    assert type(exc) is expected and exc.service == "deduplicator"


def test_non_network_transport_errors_are_not_wrapped():
    """Un esquema de URL no soportado es un error de configuración: no se arregla esperando."""
    assert transport_error("crosswalk", "el crosswalk", httpx.UnsupportedProtocol("ftp://")) is None


@pytest.mark.asyncio
async def test_network_errors_wraps_and_keeps_the_cause():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as session:
        with pytest.raises(ServiceUnavailable) as info:
            with network_errors("crosswalk", "el servicio de crosswalk"):
                await session.get("http://backend.test/")
    assert isinstance(info.value.__cause__, httpx.ConnectError)


@pytest.mark.asyncio
async def test_network_errors_lets_error_responses_through():
    """No mira el status: lo decide el cliente con `error_for_response`."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as session:
        with network_errors("crosswalk", "el servicio de crosswalk"):
            response = await session.get("http://backend.test/")
    assert response.status_code == 503


def test_network_errors_does_not_wrap_configuration_errors():
    with pytest.raises(httpx.UnsupportedProtocol):
        with network_errors("crosswalk", "el servicio de crosswalk"):
            raise httpx.UnsupportedProtocol("ftp://")


# ─── `requests` y 404 de un recurso (spec 020, D2) ────────────────────────────


@pytest.mark.parametrize(
    "error, expected",
    [
        (requests.ConnectTimeout("timeout"), ServiceTimeout),
        (requests.ReadTimeout("timeout"), ServiceTimeout),
        (requests.ConnectionError("refused"), ServiceUnavailable),
        # La respuesta se cortó a la mitad: el pedido pudo haberse procesado
        (requests.exceptions.ChunkedEncodingError("cut"), ServiceUnavailable),
    ],
)
def test_requests_network_errors_are_wrapped(error, expected):
    with pytest.raises(expected) as info:
        with network_errors("dspace", "DSpace"):
            raise error
    assert type(info.value) is expected and info.value.__cause__ is error


def test_requests_configuration_errors_are_not_wrapped():
    with pytest.raises(requests.exceptions.MissingSchema):
        with network_errors("dspace", "DSpace"):
            raise requests.exceptions.MissingSchema("dspace.test/server")


def test_missing_resource_turns_404_into_resource_not_found():
    exc = error_for_response("dspace", _response(404), "Error al leer la colección", missing_resource=True)
    assert type(exc) is ResourceNotFound
