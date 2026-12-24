"""
Tests de `JwtRestClient` contra un transporte HTTP simulado (`httpx.MockTransport`).

A diferencia de los tests que parchean `_session.get/post`, estos arman requests
reales de httpx: verifican el multipart con archivos abiertos sobre un
`AsyncClient`, el header del JWT y el cierre de la sesión.
"""

from __future__ import annotations

import httpx
import pytest

from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import ServiceUnavailable
from packages.clients.jwt_rest import DEFAULT_HTTP_TIMEOUT
from packages.clients.transient import is_transient


def _client_with(handler) -> DeduplicatorClient:
    client = DeduplicatorClient("http://dedup.test", "user", "pass", poll_interval=0.0, poll_timeout=1.0)
    client._session = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=DEFAULT_HTTP_TIMEOUT)
    return client


@pytest.mark.asyncio
async def test_full_flow_sends_multipart_and_bearer_token(tmp_path, monkeypatch):
    sedici = tmp_path / "sedici.csv"
    source = tmp_path / "source.csv"
    sedici.write_text("id,title\n1,A\n")
    source.write_text("id,title\n2,B\n")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/api/auth/login/":
            return httpx.Response(200, json={"access": "jwt-1"})
        if path == "/api/tool/deduplicator/":
            return httpx.Response(201, json={"id": 9})
        if path == "/api/tool/deduplicator/jobs/9/":
            return httpx.Response(200, json={"status": "FINISHED", "progress": 100})
        if path == "/api/tool/deduplicator/jobs/9/results/":
            return httpx.Response(200, content=b"id_document1,id_document2\n")
        return httpx.Response(404)

    async with _client_with(handler) as client:
        result = await client.detect_duplicates(str(sedici), str(source), "fuente")

    assert result == b"id_document1,id_document2\n"
    submit = seen[1]
    body = submit.read()
    assert b'name="csv_file1"' in body and b"id,title\n1,A\n" in body
    assert b'name="csv_file2"' in body and b"id,title\n2,B\n" in body
    assert submit.headers["Authorization"] == "Bearer jwt-1"
    assert client._session.is_closed


@pytest.mark.asyncio
async def test_connection_error_is_translated_and_transient():
    """El cliente no deja escapar el error de `httpx` (spec 018): lo traduce, y sigue siendo transitorio."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conexión rechazada", request=request)

    client = _client_with(handler)
    client._authenticated = True
    with pytest.raises(ServiceUnavailable) as info:
        await client._download_results(job_id=1)
    await client.aclose()

    assert info.value.service == "deduplicator"
    assert isinstance(info.value.__cause__, httpx.ConnectError)
    assert is_transient(info.value)


def test_default_http_timeout_bounds_connect_and_read():
    client = DeduplicatorClient()
    assert client._session.timeout.connect == 5.0
    assert client._session.timeout.read == 60.0
