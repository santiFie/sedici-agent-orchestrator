"""
Reanudación de jobs en CrosswalkClient y DeduplicatorClient (H7).

Antes de H7, cada reintento volvía a enviar el job entero: un `503` al descargar el resultado de una
deduplicación terminada la recalculaba hasta tres veces. Estos tests cuentan cuántos jobs recibe un
backend simulado (`httpx.MockTransport`) que conserva su estado entre una ejecución y la siguiente.
"""

from __future__ import annotations

import asyncio
import re
from types import MappingProxyType
from typing import Any, Callable, Optional

import httpx
import pytest
from langgraph.graph import START, StateGraph
from langgraph.types import RetryPolicy

import packages.bulk_import.errors.profiles as profiles_module
from packages.clients.crosswalk import CrosswalkClient
from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import JobTimedOut, ServiceError, ServiceFailed, ServiceUnavailable
from packages.clients.job_record import JobRecordStore
from packages.clients.jwt_rest import JwtRestClient
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.errors.wiring import add_node
from packages.bulk_import.nodes.crosswalk_nodes import map_sedici_to_generic
from packages.bulk_import.nodes.dedup_node import deduplicate
from packages.bulk_import.state import State

_BASE_URL = "http://backend.test"
_JOB_PATH = re.compile(r"/jobs/(\d+)/$")
_RESULT_PATH = re.compile(r"/jobs/(\d+)/re(?:sources|sults)/$")


class FakeBackend:
    """
    Backend de jobs de ambos servicios. Cada job nuevo toma el estado `new_status`.

    `status_error` y `download_error` son el status HTTP (o la excepción) con que responden la consulta
    de estado y la descarga mientras estén definidos.
    """

    def __init__(self) -> None:
        self.jobs: dict[int, dict[str, Any]] = {}
        self.new_status = "FINISHED"
        self.status_error: Any = None
        self.download_error: Any = None
        self.cancelled: list[int] = []
        self.on_poll: Optional[Callable[[dict], None]] = None

    @property
    def submitted(self) -> int:
        return len(self.jobs)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            job_id = len(self.jobs) + 1
            self.jobs[job_id] = {
                "id": job_id, "status": self.new_status, "progress": 0, "observations": None,
                "creation_date": f"2026-12-11T14:00:0{job_id}Z", "csv1_length": 10_000, "csv2_length": 700,
            }
            return httpx.Response(200, json=self.jobs[job_id])
        if request.method == "PATCH":
            self.cancelled.append(int(_JOB_PATH.search(path).group(1)))
            return httpx.Response(200, json="ok")
        if match := _RESULT_PATH.search(path):
            return self._fail(self.download_error) or httpx.Response(200, content=f"resultado {match.group(1)}".encode())
        job = self.jobs.get(int(_JOB_PATH.search(path).group(1)))
        if error := self._fail(self.status_error):
            return error
        if job is None:
            return httpx.Response(404, json={"error": "no encontrado"})
        if self.on_poll:
            self.on_poll(job)
        return httpx.Response(200, json=job)

    @staticmethod
    def _fail(error: Any) -> Optional[httpx.Response]:
        if isinstance(error, Exception):
            raise error
        return httpx.Response(error, text="error") if error else None


@pytest.fixture
def backend(monkeypatch, no_real_job_cancellation) -> FakeBackend:
    """Todos los clientes que se creen hablan con el backend simulado, sin login y sin esperas."""
    fake = FakeBackend()
    original_init = JwtRestClient.__init__

    def init(self, base_url: Any = None, *args: Any, **kwargs: Any) -> None:
        original_init(self, _BASE_URL, *args, **{**kwargs, "poll_interval": 0.001})
        self._session = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
        self._authenticated = True

    monkeypatch.setattr(JwtRestClient, "__init__", init)

    async def record_cancellation(job_id: int) -> None:
        fake.cancelled.append(job_id)

    # El conftest reemplaza la cancelación del deduplicador: se anota en el backend simulado
    no_real_job_cancellation.side_effect = record_cancellation
    return fake


class Service:
    """Ejecuta un job de uno de los dos servicios, siempre con las mismas entradas y el mismo registro."""

    def __init__(self, kind: str, tmp_path) -> None:
        self.kind = kind
        self.first, self.second = tmp_path / "first.csv", tmp_path / "second"
        self.first.write_text("id,title\n1,a\n")
        self.second.write_text("[]")
        self.store = JobRecordStore.for_output(str(tmp_path / "out.csv"))

    async def run(self, **client_options: Any) -> bytes:
        if self.kind == "crosswalk":
            client = CrosswalkClient(**client_options)
            return await client.run_crosswalk(str(self.first), str(self.second), job_store=self.store)
        client = DeduplicatorClient(**client_options)
        return await client.detect_duplicates(str(self.first), str(self.second), "fuente", job_store=self.store)


@pytest.fixture(params=["crosswalk", "dedup"])
def service(request, tmp_path) -> Service:
    return Service(request.param, tmp_path)


@pytest.fixture
def dedup(tmp_path) -> Service:
    return Service("dedup", tmp_path)


@pytest.fixture
def crosswalk(tmp_path) -> Service:
    return Service("crosswalk", tmp_path)


# ---------------------------------------------------------------------------
# Qué se retoma y qué se reenvía (§3.3 del plan)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_finished_job_is_only_downloaded_again(service, backend):
    """Repetir el nodo tras el éxito (caída antes del checkpoint) descarga el mismo resultado sin recalcular."""
    assert await service.run() == b"resultado 1"
    assert await service.run() == b"resultado 1"
    assert backend.submitted == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["download_error", "status_error"])
async def test_outage_after_submitting_does_not_send_a_second_job(service, backend, failing):
    """
    Qué verifica: con el backend caído después del envío, cada intento falla sin reenviar; al volver, se retoma.
    Por qué importa: es el caso medido en H7 (tres envíos por un `503`).
    """
    setattr(backend, failing, 503)
    for _ in range(2):
        with pytest.raises(ServiceUnavailable) as info:
            await service.run(**({"stall_timeout": 0.01} if service.kind == "dedup" else {}))
        assert info.value.http_status == 503

    setattr(backend, failing, None)
    assert await service.run() == b"resultado 1"
    assert backend.submitted == 1 and backend.cancelled == []


@pytest.mark.asyncio
async def test_network_error_when_resuming_keeps_the_job(service, backend):
    """Sin conexión al retomar no se sabe nada del job: el error de red es transitorio y el registro queda."""
    await service.run()
    backend.status_error = httpx.ConnectError("sin red")
    with pytest.raises(ServiceUnavailable):
        await service.run()
    backend.status_error = None
    await service.run()
    assert backend.submitted == 1


def _drop(backend: FakeBackend) -> None:
    backend.jobs[99] = backend.jobs.pop(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("spoil", [
    lambda backend: backend.jobs[1].update(status="FAILED"),
    lambda backend: backend.jobs[1].update(status="CANCELLED"),
    lambda backend: backend.jobs[1].update(creation_date="2030-01-01T00:00:00Z"),
    _drop,
], ids=["failed", "cancelled", "otro_job_con_el_mismo_id", "borrado"])
async def test_job_that_is_no_longer_valid_is_sent_again(service, backend, spoil):
    """Un job muerto, borrado o ajeno no se retoma: si no, el nodo quedaría atado a un resultado imposible o ajeno."""
    await service.run()
    spoil(backend)
    before = backend.submitted
    result = await service.run()
    assert backend.submitted == before + 1
    assert result == f"resultado {backend.submitted}".encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["first", "second"])
async def test_changed_input_sends_a_new_job(service, backend, changed):
    """Si el operador corrige un CSV o se regenera el config, el resultado anterior no sirve."""
    await service.run()
    getattr(service, changed).write_text("otro contenido")
    assert await service.run() == b"resultado 2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_jobs"),
    [
        (404, 2), (409, 2), (500, 2), (401, 1), (503, 1),
        # Errores de red: el cliente los traduce a `ServiceUnavailable` / `ServiceTimeout` (spec 018)
        (httpx.ConnectError("sin red"), 1), (httpx.ReadTimeout("lento"), 1),
    ],
    ids=["404", "409", "500", "401", "503", "network", "read-timeout"],
)
async def test_download_error_decides_if_the_job_is_kept(service, backend, status, expected_jobs):
    """
    Qué verifica: un error definitivo al descargar descarta el job; uno transitorio (status o red) o de
    credenciales, no.
    Por qué importa: conservarlo siempre repetiría el mismo `404` en cada "reintentar más tarde", y
    descartarlo ante un corte de red reenviaría un job que ya terminó.
    """
    backend.download_error = status
    with pytest.raises(ServiceError):
        await service.run()
    backend.download_error = None
    await service.run()
    assert backend.submitted == expected_jobs


@pytest.mark.asyncio
async def test_without_store_every_call_sends_a_job(service, backend):
    """La validación de SourceToGeneric usa el cliente sin registro: conserva el comportamiento anterior."""
    service.store = None
    await service.run()
    await service.run()
    assert backend.submitted == 2


# ---------------------------------------------------------------------------
# Esperas que se abandonan (§3.4 del plan)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_crosswalk_timeout_gets_one_second_chance(crosswalk, backend):
    """
    Qué verifica: el primer vencimiento conserva el job; el segundo lo cancela y el tercer intento envía otro.
    Por qué importa: un job lento se aprovecha, pero uno muerto no se espera para siempre.
    """
    backend.new_status = "IN_PROGRESS"
    for expected_cancelled in ([], [1]):
        with pytest.raises(JobTimedOut):
            await crosswalk.run(poll_timeout=0.02)
        assert (backend.submitted, backend.cancelled) == (1, expected_cancelled)

    backend.new_status = "FINISHED"
    assert await crosswalk.run() == b"resultado 2"


@pytest.mark.asyncio
async def test_crosswalk_cancelled_job_fails_without_waiting(crosswalk, backend):
    """El backend ahora puede terminar un crosswalk en `CANCELLED`: antes se esperaban los 300 s."""
    backend.new_status = "CANCELLED"
    with pytest.raises(ServiceFailed, match="fue cancelado"):
        await asyncio.wait_for(crosswalk.run(), timeout=2)


@pytest.mark.asyncio
async def test_stalled_dedup_is_cancelled_and_sent_again(dedup, backend):
    """El backend responde pero el job no avanza: se cancela, y el próximo intento no puede retomarlo."""
    backend.new_status = "IN_PROGRESS"
    with pytest.raises(ServiceError):
        await dedup.run(stall_timeout=0.01)
    assert backend.cancelled == [1]

    backend.new_status = "FINISHED"
    assert await dedup.run() == b"resultado 2"


@pytest.mark.asyncio
async def test_cancelling_the_run_cancels_and_forgets_the_dedup_job(dedup, backend):
    """Decisión P3: cancelar el run cancela el job de deduplicación, y la próxima ejecución envía otro."""
    backend.new_status = "IN_PROGRESS"
    task = asyncio.create_task(dedup.run())
    while dedup.store.load() is None:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.cancelled == [1]
    assert dedup.store.load() is None


@pytest.mark.asyncio
async def test_cancelling_while_resuming_also_cancels_the_dedup_job(dedup, backend, monkeypatch):
    """P3 también vale si el run se cancela mientras se consulta el job a retomar, antes de esperarlo."""
    await dedup.run()
    started = asyncio.Event()

    async def hang(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(httpx.AsyncClient, "get", hang)
    task = asyncio.create_task(dedup.run())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.cancelled == [1]
    assert dedup.store.load() is None


@pytest.mark.asyncio
async def test_resumed_dedup_uses_the_recorded_sizes_and_keeps_beating(dedup, backend, monkeypatch):
    """
    Qué verifica: al retomar, `stall_timeout` sale de los tamaños registrados y `on_progress` sigue latiendo.
    Por qué importa: sin tamaños se usaría el mínimo (un job grande parecería colgado) y sin latidos vencería el
    `idle_timeout` del nodo.
    """
    backend.download_error = 503
    with pytest.raises(ServiceError):
        await dedup.run()
    backend.download_error = None
    backend.jobs[1].update(status="IN_PROGRESS", progress=40)

    def advance(job: dict) -> None:
        job["progress"] += 20
        if job["progress"] >= 100:
            job["status"] = "FINISHED"

    backend.on_poll = advance
    sizes: list[tuple] = []
    monkeypatch.setattr(
        DeduplicatorClient, "estimate_stall_timeout", classmethod(lambda cls, *args: sizes.append(args) or 5.0),
    )
    beats: list[float] = []
    result = await DeduplicatorClient().detect_duplicates(
        str(dedup.first), str(dedup.second), "fuente", on_progress=beats.append, job_store=dedup.store,
    )

    assert result == b"resultado 1" and backend.submitted == 1
    assert sizes == [(10_000, 700)]
    assert beats == [0.0, 80.0]


# ---------------------------------------------------------------------------
# Nodo real con su RetryPolicy
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "node"), [
    ("Deduplicate", deduplicate), ("MapSediciToGeneric", map_sedici_to_generic),
])
async def test_automatic_retries_send_a_single_job(backend, monkeypatch, tmp_path, name, node):
    """
    Qué verifica: con la `RetryPolicy` y el `error_handler` reales, dos `503` al descargar se resuelven con un envío.
    Por qué importa: prueba el registro de punta a punta, incluido que el nodo lo pase al cliente.
    """
    fast_retry = RetryPolicy(max_attempts=3, initial_interval=0.001, jitter=False, retry_on=is_transient)
    monkeypatch.setattr(profiles_module, "RETRY_POLICIES", MappingProxyType({
        kind: fast_retry if policy is not None else None
        for kind, policy in profiles_module.RETRY_POLICIES.items()
    }))
    paths = {key: str(tmp_path / key) for key in ("sedici", "source", "config", "dedup.csv", "generic.csv")}
    for key in ("sedici", "source", "config"):
        (tmp_path / key).write_text("id,title\n1,a\n")

    downloads: list[int] = []
    original = backend._fail

    def fail_twice(error: Any) -> Optional[httpx.Response]:
        if error == "download":
            downloads.append(1)
            return httpx.Response(503, text="error") if len(downloads) < 3 else None
        return original(error)

    backend.download_error = "download"
    backend._fail = fail_twice

    graph = StateGraph(State)
    add_node(graph, name, node)
    graph.add_edge(START, name)
    if name == "Deduplicate":
        graph.add_node("ErrorReview[Deduplicate]", lambda state: {})
    result = await graph.compile().ainvoke({
        "source_name": "fuente",
        "generic_sedici_csv_path": paths["sedici"] if name == "Deduplicate" else paths["generic.csv"],
        "generic_source_csv_path": paths["source"],
        "dedup_output_csv_path": paths["dedup.csv"],
        "repository_csv_path": paths["sedici"],
        "sedici_crosswalk_config": paths["config"],
    })

    assert not (result.get("node_errors") or {}).get(name) and "termination" not in result
    assert len(downloads) == 3 and backend.submitted == 1
