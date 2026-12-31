"""
Tests de integración de los timeouts (H5) contra servicios que **no responden**.

El servidor de prueba acepta la conexión TCP y no contesta nunca (un servicio colgado: el
modo de falla silencioso de Avižienis, el peor porque ningún mecanismo lo detecta). No usa
Docker ni servicios externos: son sockets reales en 127.0.0.1, con el stack HTTP real
(httpx, requests, LangGraph).

Verifica:
  - el timeout por request de los clientes (antes se colgaban para siempre);
  - el `TimeoutPolicy` del nodo en el grafo compilado: el error sale clasificado y sin
    reintento automático (una sola conexión);
  - el timeout por defecto de `DSpaceClient` y los nodos de DSpace sobre un DSpace colgado;
  - el reintento de los enrichers: espera lo que pide `Retry-After` y no repite un 401;
  - el timeout por falta de progreso del deduplicador: un job que deja de avanzar falla con
    `JobTimedOut` y se pide su cancelación; uno que avanza no se corta aunque dure más que el umbral.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import TimeoutPolicy

import packages.bulk_import.errors.profiles as profiles_module
import packages.bulk_import.subgraphs.export as export_module
import packages.clients.dspace as dspace_client_module
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.errors.wiring import add_error_edges, add_node
from packages.bulk_import.nodes.crosswalk_nodes import map_source_to_generic
from packages.bulk_import.nodes.dspace_target_node import validate_dspace_target
from packages.bulk_import.state import State
from packages.bulk_import.utils.config import config
from packages.clients.crosswalk import CrosswalkClient
from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import JobTimedOut, ServiceTimeout
from packages.clients.jwt_rest import DEFAULT_HTTP_TIMEOUT

pytestmark = pytest.mark.integration

VALID_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"


def patch_credentials():
    """Credenciales de prueba: el login las exige antes de hacer el request."""
    return patch.multiple(config, CROSSWALK_API_USERNAME="user", CROSSWALK_API_PASSWORD="pass", create=True)


def _config_url(url: str):
    """Apunta el backend de Crosswalk/Deduplicador (`CROSSWALK_API_URL`) al servidor de prueba."""
    return patch.object(config, "CROSSWALK_API_URL", url)


class HungServer:
    """Servidor TCP que acepta conexiones y no contesta. Cuenta las conexiones recibidas."""

    def __init__(self) -> None:
        self.connections = 0
        self.url = ""
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        async def handler(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connections += 1
            self._writers.append(writer)
            await asyncio.sleep(3600)

        self._server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server:
            self._server.close()


@pytest_asyncio.fixture
async def hung_server():
    server = HungServer()
    await server.start()
    yield server
    await server.stop()


# ---------------------------------------------------------------------------
# Clientes REST (Crosswalk / Deduplicador)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rest_client_read_timeout_on_hung_service(hung_server):
    """Sin `timeout`, el login esperaba para siempre; ahora vence y el error es transitorio."""
    client = CrosswalkClient(hung_server.url, "user", "pass", http_timeout=httpx.Timeout(0.5, connect=0.5))

    started = time.monotonic()
    with pytest.raises(ServiceTimeout) as info:
        await client.login()
    await client.aclose()

    assert time.monotonic() - started < 3
    assert isinstance(info.value.__cause__, httpx.ReadTimeout)
    assert is_transient(info.value)


def test_default_http_timeout_is_bounded():
    assert DEFAULT_HTTP_TIMEOUT.connect == 5.0
    assert DEFAULT_HTTP_TIMEOUT.read == 60.0


@pytest.mark.asyncio
async def test_node_timeout_policy_on_hung_crosswalk(hung_server, monkeypatch, tmp_path):
    """
    `MapSourceToGeneric` real en un grafo compilado, con el servicio colgado y un `TimeoutPolicy`
    corto: el error queda como `CROSSWALK_JOB_TIMEOUT` y el nodo **no se reintenta** (una sola
    conexión; reintentar reenviaría el job).
    """
    profile = profiles_module.get_profile("MapSourceToGeneric")
    monkeypatch.setitem(
        profiles_module._PROFILES, "MapSourceToGeneric",
        # Sin revisión: el error queda abierto en el estado y el grafo de prueba no necesita el nodo ErrorReview
        dataclasses.replace(profile, timeout=TimeoutPolicy(run_timeout=0.5), review=False),
    )
    graph = StateGraph(State)
    add_node(graph, "MapSourceToGeneric", map_source_to_generic)
    graph.add_edge(START, "MapSourceToGeneric")
    add_error_edges(graph, "MapSourceToGeneric", END)
    compiled = graph.compile()

    # El nodo lee la fuente y el config para separar autores y temas antes de llamar al servicio
    source, crosswalk_config = tmp_path / "source.csv", tmp_path / "config.json"
    source.write_text("title\nUn título\n", encoding="utf-8")
    crosswalk_config.write_text(json.dumps([[], {}]), encoding="utf-8")

    started = time.monotonic()
    with patch_credentials(), _config_url(hung_server.url):
        result = await compiled.ainvoke({
            "source_csv_path": str(source),
            "source_crosswalk_config": str(crosswalk_config),
            "generic_source_csv_path": str(tmp_path / "generic.csv"),
            "node_errors": {},
        })

    err = result["node_errors"]["MapSourceToGeneric"]
    assert err.code == "CROSSWALK_JOB_TIMEOUT"
    assert time.monotonic() - started < 5
    assert hung_server.connections == 1


# ---------------------------------------------------------------------------
# DSpace
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dspace_client_times_out_on_hung_server(hung_server, monkeypatch):
    """El login de `DSpaceClient` (el primer GET) vence en lugar de bloquear el hilo."""
    monkeypatch.setattr(dspace_client_module, "DEFAULT_TIMEOUT", (0.5, 0.5))
    client = dspace_client_module.DSpaceClient(hung_server.url, "a@b.c", "x")

    started = time.monotonic()
    with pytest.raises(ServiceTimeout) as info:
        await asyncio.to_thread(client.login)

    assert time.monotonic() - started < 3
    assert is_transient(info.value)


@pytest.mark.asyncio
async def test_validate_dspace_target_on_hung_dspace_raises(hung_server, monkeypatch):
    """`ValidateDspaceTarget` con DSpace colgado libera el hilo y deja escapar el timeout, para su RetryPolicy (H6)."""
    monkeypatch.setattr(dspace_client_module, "DEFAULT_TIMEOUT", (0.5, 0.5))
    monkeypatch.setattr(
        "packages.bulk_import.nodes.dspace_target_node.dspace_client",
        lambda: dspace_client_module.DSpaceClient(hung_server.url, "a@b.c", "x"),
    )

    started = time.monotonic()
    with pytest.raises(ServiceTimeout):
        await validate_dspace_target({"dspace_collection": VALID_COLLECTION})

    assert time.monotonic() - started < 3


@pytest.mark.asyncio
async def test_export_subgraph_node_timeout_on_hung_dspace(hung_server, monkeypatch):
    """
    El `TimeoutPolicy` de `ValidateDspaceTarget` en el `ExportSubgraph` real: vence antes que el
    request del cliente (que sigue en su hilo) y pausa en la revisión con `DSPACE_UNAVAILABLE`.
    """
    profile = profiles_module.get_profile("ValidateDspaceTarget")
    monkeypatch.setitem(
        profiles_module._PROFILES, "ValidateDspaceTarget",
        dataclasses.replace(profile, timeout=TimeoutPolicy(run_timeout=0.3)),
    )
    monkeypatch.setattr(dspace_client_module, "DEFAULT_TIMEOUT", (2.0, 2.0))  # el hilo termina solo a los 2 s
    monkeypatch.setattr(
        "packages.bulk_import.nodes.dspace_target_node.dspace_client",
        lambda: dspace_client_module.DSpaceClient(hung_server.url, "a@b.c", "x"),
    )

    async def noop(state: dict) -> dict:
        return {}

    for name in ("generate_sedici_target_crosswalk_config", "map_to_sedici_format",
                 "metadata_corrections", "generate_saf_to_import"):
        monkeypatch.setattr(export_module, name, noop)

    graph = await export_module.build_export_subgraph(checkpointer=InMemorySaver())
    started = time.monotonic()
    result = await graph.ainvoke(
        {"dspace_collection": VALID_COLLECTION, "node_errors": {}},
        {"configurable": {"thread_id": "h5-hung-dspace"}},
    )

    payload = result["__interrupt__"][0].value
    assert payload["node"] == "ErrorReview[ValidateDspaceTarget]"
    assert payload["evidence"][0]["items"]["Code"] == "DSPACE_UNAVAILABLE"
    assert time.monotonic() - started < 1.8  # cortó el deadline del nodo, no el timeout del request


# ---------------------------------------------------------------------------
# Enrichers: Retry-After y errores permanentes
# ---------------------------------------------------------------------------

CROSSREF_BODY = {
    "status": "ok",
    "message": {"title": ["Un título"], "author": [], "published": {"date-parts": [[2024]]}, "ISSN": [], "type": "journal-article"},
}


class _ScriptedServer:
    """Servidor HTTP en un hilo que responde según un guion `[(status, headers, body), ...]` y cuenta pedidos."""

    def __init__(self, script: list[tuple[int, dict[str, str], Any]]) -> None:
        self.script = list(script)
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests += 1
                status, headers, body = outer.script.pop(0) if outer.script else outer.script_last
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_: Any) -> None:
                pass

        self.script_last = script[-1]
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.mark.asyncio
async def test_enricher_waits_for_retry_after_then_succeeds():
    """Un 429 con `Retry-After: 1` se espera ~1 s (el backoff fijo anterior esperaba 2 s o más) y el segundo intento responde."""
    from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher

    server = _ScriptedServer([(429, {"Retry-After": "1"}, {}), (200, {}, CROSSREF_BODY)])
    enricher = CrossrefEnricher(email="t@example.org")
    enricher.base_url = server.url
    try:
        started = time.monotonic()
        result = await enricher.enrich_by_doi("10.1000/x", schema="generic")
        elapsed = time.monotonic() - started
    finally:
        await enricher.aclose()
        server.close()

    assert result.get("title") == "Un título"
    assert server.requests == 2
    assert 0.9 <= elapsed < 2.0


@pytest.mark.asyncio
async def test_enricher_does_not_retry_permanent_errors():
    """Un 401 no se repite: un solo pedido y se informa como error del servicio."""
    from packages.bulk_import.clients.enrichers.base_enricher import EnricherServiceError
    from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher

    server = _ScriptedServer([(401, {}, {})])
    enricher = CrossrefEnricher(email="t@example.org")
    enricher.base_url = server.url
    try:
        started = time.monotonic()
        with pytest.raises(EnricherServiceError):
            await enricher.enrich_by_doi("10.1000/x", schema="generic")
        elapsed = time.monotonic() - started
    finally:
        await enricher.aclose()
        server.close()

    assert server.requests == 1
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# Deduplicador: timeout por falta de progreso (servidor de jobs con guion)
# ---------------------------------------------------------------------------

class _JobServer:
    """
    Backend del deduplicador de mentira: login, alta del job, `progress` según un guion y `PATCH`
    de cancelación. El guion es una lista de valores de `progress`; al agotarse repite el último
    (un job que se cuelga) o termina en `FINISHED` si `finish` es True.
    """

    def __init__(self, progress_script: list[float], finish: bool = False) -> None:
        self.progress_script = list(progress_script)
        self.finish = finish
        self.polls = 0
        self.cancel_requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: Any) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path.startswith("/api/auth/login"):
                    self._reply(200, {"access": "token"})
                else:
                    self._reply(200, {"id": 1, "csv1_length": 10_000, "csv2_length": 10})

            def do_GET(self) -> None:  # noqa: N802
                outer.polls += 1
                index = outer.polls - 1
                if index < len(outer.progress_script):
                    self._reply(200, {"status": "IN_PROGRESS", "progress": outer.progress_script[index]})
                elif outer.finish:
                    self._reply(200, {"status": "FINISHED", "progress": 100})
                else:
                    self._reply(200, {"status": "IN_PROGRESS", "progress": outer.progress_script[-1]})

            def do_PATCH(self) -> None:  # noqa: N802
                outer.cancel_requests += 1
                self._reply(200, "Deduplication was successfully cancelled")

            def log_message(self, *_: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _csv_files(tmp_path) -> tuple[str, str]:
    first, second = tmp_path / "a.csv", tmp_path / "b.csv"
    first.write_text("id,title\n1,A\n")
    second.write_text("id,title\n2,B\n")
    return str(first), str(second)


@pytest.mark.asyncio
async def test_dedup_job_that_stops_advancing_fails_and_is_cancelled(tmp_path):
    """El job llega al 20 % y se cuelga: falla a los `stall_timeout`, con el job_id, y se pide cancelarlo."""
    server = _JobServer([5.0, 10.0, 20.0])
    seen: list[float] = []
    try:
        started = time.monotonic()
        async with DeduplicatorClient(server.url, "user", "pass", poll_interval=0.05, stall_timeout=0.4) as client:
            with pytest.raises(JobTimedOut) as info:
                await client.detect_duplicates(*_csv_files(tmp_path), "fuente", on_progress=seen.append)
        elapsed = time.monotonic() - started
    finally:
        server.close()

    assert info.value.job_cancelled is True and info.value.job_id == 1
    assert "20.00%" in str(info.value)
    assert seen == [0.0, 5.0, 10.0, 20.0]       # un latido por cambio de progreso, ninguno después de colgarse
    assert 0.4 <= elapsed < 3
    assert server.cancel_requests == 1


@pytest.mark.asyncio
async def test_dedup_job_that_keeps_advancing_is_not_cut_off_by_the_stall_timeout(tmp_path):
    """El job dura 1,5 s contra un `stall_timeout` de 0,4 s, pero avanza en cada consulta: termina bien."""
    server = _JobServer([float(i) for i in range(1, 30)], finish=True)
    try:
        async with DeduplicatorClient(server.url, "user", "pass", poll_interval=0.05, stall_timeout=0.4) as client:
            with patch.object(client, "_download_results", return_value=b"id_document1\n"):
                result = await client.detect_duplicates(*_csv_files(tmp_path), "fuente")
    finally:
        server.close()

    assert result == b"id_document1\n"
    assert server.polls >= 30
    assert server.cancel_requests == 0
