"""
Tests de `DSpaceClient` (spec 020, D1 y D2): sesión, traducción de fallas, timeouts y procesos.

DSpace se simula a nivel de la sesión HTTP (`dspace_server.py`), así que corre todo el cliente.
"""

from __future__ import annotations

import pytest
import requests

from packages.clients.dspace import DEFAULT_TIMEOUT, DSpaceClient
from packages.clients.errors import (
    AuthRejected,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceFailed,
    ServiceNotConfigured,
    ServiceTimeout,
    ServiceUnavailable,
)

from .dspace_server import BASE_URL, FakeDSpaceServer


@pytest.fixture
def server():
    return FakeDSpaceServer()


# ─── Login y sesión ───────────────────────────────────────────────────────────


def test_login_sends_the_csrf_token_and_keeps_the_jwt(server):
    client = server.client()
    client.login()
    client.get_collection("abc")

    login, collection = server.requests[1], server.requests[2]
    assert login.headers["X-XSRF-TOKEN"] == "csrf-1"
    assert login.body == "user=admin%40test&password=secreto"
    assert collection.headers["Authorization"] == "Bearer jwt-1"


@pytest.mark.parametrize("missing", ["base_url", "email", "password"])
@pytest.mark.parametrize("operation", ["login", "get"])
def test_missing_settings_fail_without_calling_dspace(server, missing, operation):
    settings = {"base_url": BASE_URL, "email": "a@test", "password": "x", missing: ""}
    client = DSpaceClient(**settings)
    client.session.mount("http://", server)
    with pytest.raises(ServiceNotConfigured, match="DSPACE_BASE_URL"):
        client.login() if operation == "login" else client.get("/api/core/items")
    assert server.calls == []


def test_expired_session_is_renewed_and_the_request_repeated(server):
    server.script["collection"] = [401]
    assert server.client().get_collection("abc") == {"ok": True}
    assert server.calls == ["collection", "status", "login", "collection"]


def test_session_is_renewed_only_once(server):
    server.script["collection"] = [401, 401]
    with pytest.raises(AuthRejected):
        server.client().get_collection("abc")
    assert server.calls.count("login") == 1


def test_rejected_credentials(server):
    server.script["login"] = [401]
    with pytest.raises(AuthRejected) as info:
        server.client().login()
    assert info.value.http_status == 401


@pytest.mark.parametrize(
    "step, outcome",
    [("status", 404), ("status", (200, "<html>otro sitio</html>")), ("login", 404), ("login", (200, ""))],
    ids=["status_404", "without_csrf", "login_404", "without_jwt"],
)
def test_a_url_that_is_not_dspace_is_a_protocol_mismatch(server, step, outcome):
    """No es una colección inexistente: el mensaje nombra la URL configurada."""
    server.script[step] = [outcome]
    with pytest.raises(ProtocolMismatch, match=BASE_URL):
        server.client().login()


# ─── Traducción de fallas ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "outcome, expected",
    [
        (403, AuthRejected),
        (404, ResourceNotFound),
        (405, ProtocolMismatch),
        (400, RequestRejected),
        (422, RequestRejected),
        (408, ServiceUnavailable),
        (429, ServiceUnavailable),
        (502, ServiceUnavailable),
        (503, ServiceUnavailable),
        (504, ServiceUnavailable),
        (500, ServiceFailed),
        (requests.ReadTimeout("lento"), ServiceTimeout),
        (requests.ConnectionError("caído"), ServiceUnavailable),
        ((200, "<html>"), ProtocolMismatch),
    ],
)
def test_failures_are_translated(server, outcome, expected):
    server.script["collection"] = [outcome]
    with pytest.raises(expected) as info:
        server.client().get_collection("abc")
    assert type(info.value) is expected and info.value.service == "dspace"


def test_error_keeps_the_status_and_the_response_text(server):
    """El MCP arma con esto el mismo texto de error que antes."""
    server.script["collection"] = [(422, "falta el nombre")]
    with pytest.raises(RequestRejected) as info:
        server.client().get_collection("abc")
    assert (info.value.http_status, info.value.detail) == (422, "falta el nombre")


# ─── Métodos HTTP ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_writes_send_the_csrf_token(server, method):
    getattr(server.client(), method)("/api/core/items/1")
    assert server.requests[-1].headers["X-XSRF-TOKEN"] == "csrf-1"


def test_responses_without_content(server):
    client = server.client()
    server.script["other"] = [(204, ""), (204, ""), (204, "")]
    assert client.get("/api/x") == {}
    assert client.post("/api/x") == {"status_code": 204}
    assert client.post_uri_list("/api/x", "http://dspace.test/tarea/1") == {}
    assert server.requests[-1].headers["Content-Type"] == "text/uri-list"


# ─── Timeouts (H5) ────────────────────────────────────────────────────────────


def test_every_request_has_a_bounded_timeout(server):
    connect, read = DEFAULT_TIMEOUT
    assert 0 < connect <= 10 and 0 < read <= 120
    client = server.client()
    client.login()
    client.launch_script("import", [])
    assert {timeout for _, timeout in server.timeouts} == {DEFAULT_TIMEOUT}


def test_explicit_timeout_also_covers_the_session_renewal(server):
    """Si no, una sesión vencida durante la espera estiraría una consulta corta."""
    server.script["process"] = [401]
    server.client().get_process("42", timeout=(1, 2))
    assert {timeout for _, timeout in server.timeouts} == {(1, 2)}
    assert "login" in server.calls


# ─── Scripts y procesos ───────────────────────────────────────────────────────


def test_launch_script_sends_a_multipart_with_the_file(server):
    parameters = [{"name": "-z", "value": "lote.zip"}]
    process = server.client().launch_script("import", parameters, upload=("lote.zip", b"contenido"))

    request = server.requests[-1]
    assert process["processId"] == 42
    assert request.url == f"{BASE_URL}/api/system/scripts/import/processes"
    assert request.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'[{"name": "-z", "value": "lote.zip"}]' in request.body
    assert b'filename="lote.zip"' in request.body and b"contenido" in request.body


@pytest.mark.parametrize("body", ["", "<html>", ["lista"]])
def test_unreadable_launch_response_has_no_process_id(server, body):
    """DSpace aceptó el pedido: no puede parecer un rechazo."""
    server.script["launch"] = [(202, body)]
    assert "processId" not in server.client().launch_script("import", [])


def test_process_files_are_downloaded_by_type(server):
    client = server.client()
    files = client.process_files("42")
    assert client.download_process_file(files, "mapfile").startswith("item_000")
    # El enlace trae otro host: se usa el configurado
    assert server.requests[-1].url.startswith(BASE_URL)
    assert client.download_process_file(files, "exportCSV") is None
