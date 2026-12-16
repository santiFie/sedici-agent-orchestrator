"""
Tests del timeout por defecto de `DSpaceClient` (H5).

Sin timeout, un DSpace colgado deja el request (y el hilo de `asyncio.to_thread`
que lo ejecuta) esperando para siempre aunque venza el `TimeoutPolicy` del nodo.
"""

from unittest.mock import patch

import requests

from mcps.dspace_mcp.src.dspace_client import DEFAULT_TIMEOUT, DSpaceClient


def _client() -> DSpaceClient:
    return DSpaceClient("http://dspace.test/server", "admin@test", "secreto")


def test_default_timeout_bounds_connect_and_read():
    connect, read = DEFAULT_TIMEOUT
    assert 0 < connect <= 10 and 0 < read <= 120


def test_session_applies_default_timeout():
    """Cubre también los requests que las tools hacen directo sobre `client.session`."""
    client = _client()
    with patch.object(requests.Session, "request") as mock_request:
        client.session.post("http://dspace.test/server/api/x", files={"file": b"zip"})

    assert mock_request.call_args.kwargs["timeout"] == DEFAULT_TIMEOUT


def test_explicit_timeout_is_respected():
    client = _client()
    with patch.object(requests.Session, "request") as mock_request:
        client.session.get("http://dspace.test/server/api/x", timeout=3)

    assert mock_request.call_args.kwargs["timeout"] == 3


def test_helpers_go_through_the_session_with_timeout():
    client = _client()
    response = requests.Response()
    response.status_code = 200
    response._content = b"{}"
    response.headers["Content-Type"] = "application/json"
    with patch.object(requests.Session, "request", return_value=response) as mock_request:
        client.get("/api/core/collections/abc")

    assert mock_request.call_args.kwargs["timeout"] == DEFAULT_TIMEOUT
