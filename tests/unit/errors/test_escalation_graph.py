"""
Tests de escalamiento de H4 con el grafo compilado (D19, §6 del plan).

Usan el `CrosswalkDedupSubgraph` real (perfiles, `RetryPolicy`, `error_handler`,
router y `ErrorReview[Deduplicate]`) dentro de un grafo padre con
`InMemorySaver` y `FinalizePipeline`, que es lo que ve el pipeline. Los nodos
anteriores a `Deduplicate` y `MetadataReconciliation` son stubs y el servicio de
deduplicación es un doble. Las esperas de la `RetryPolicy` se reducen para que
los reintentos no demoren el test.

El camino `human_recoverable` con `retry`/`change_collection` y el `abort` del
destino en DSpace están en test_dspace_import_flow.py.
"""

from __future__ import annotations

import asyncio
import json
import dataclasses

from types import MappingProxyType
from typing import Any, Callable, Optional
from unittest.mock import AsyncMock

import pytest
import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy, TimeoutPolicy

import packages.bulk_import.errors.profiles as profiles_module
import packages.bulk_import.subgraphs.crosswalk_dedup as crosswalk_dedup_module
from packages.clients.deduplicator import as_data_rejection
from packages.clients.errors import AuthRejected, RequestRejected, ServiceFailed, ServiceUnavailable
from packages.bulk_import.errors.contract import ErrorCategory
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.nodes.termination_node import finalize_pipeline
from packages.bulk_import.state import State

_FAST_RETRY = RetryPolicy(max_attempts=3, initial_interval=0.001, jitter=False, retry_on=is_transient)
_DEDUP_CSV = b"id_document1,id_document2,similarity\n1,2,0.05\n"


_GENERIC_CSV = "id,title,author,date,type\n1,Un titulo,Perez,2020,Articulo\n2,Otro,Gomez,2021,Articulo\n"


class _Ticks:
    """Un job que avanza: llama a `on_progress` `ticks` veces, una cada `interval` s, y puede colgarse al final."""

    def __init__(self, ticks: int, interval: float, then_hang: bool = False) -> None:
        self.ticks, self.interval, self.then_hang = ticks, interval, then_hang

    async def run(self, on_progress: Any) -> bytes:
        for tick in range(self.ticks):
            await asyncio.sleep(self.interval)
            on_progress(float(tick))
        if self.then_hang:
            await asyncio.sleep(3600)
        return _DEDUP_CSV


class _Service:
    """Deduplicador doble: cada llamada consume el siguiente resultado (excepción o bytes)."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def detect_duplicates(self, on_progress: Any = None, **_: Any) -> bytes:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else _DEDUP_CSV
        if outcome is _HANG:
            await asyncio.sleep(3600)
        if isinstance(outcome, _Ticks):
            return await outcome.run(on_progress)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        pass


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """
    Devuelve `build(service_outcomes, map_source=None)`, que arma el grafo y
    retorna `run(value)` para invocar o reanudar el mismo thread.
    `run.calls` registra los stubs ejecutados y `run.service` el deduplicador.
    Los CSV genéricos existen (dos ítems válidos): la opción `provide_manual_csv`
    valida contra ellos. El config de la fuente también existe: uno indicado que no
    se puede leer es fatal (`CONFIG_UNREADABLE`).
    """
    monkeypatch.setattr(profiles_module, "RETRY_POLICIES", MappingProxyType({
        kind: (_FAST_RETRY if policy is not None else None)
        for kind, policy in profiles_module.RETRY_POLICIES.items()
    }))
    (tmp_path / "generic_source.csv").write_text(_GENERIC_CSV, encoding="utf-8")
    (tmp_path / "generic_sedici.csv").write_text(_GENERIC_CSV, encoding="utf-8")
    (tmp_path / "cfg.json").write_text(
        '[[{"left": "title", "replace": "title"}], {"original_separator": "||"}]', encoding="utf-8",
    )

    async def build(
        service_outcomes: list[Any],
        map_source: Optional[Callable[[dict], dict]] = None,
    ):
        calls: list[str] = []

        # Los stubs son async: algunos reemplazan nodos con `TimeoutPolicy`, que LangGraph solo acepta async
        def stub(name: str):
            async def node(state: dict) -> dict:
                calls.append(name)
                return {}
            return node

        for attr, name in [
            ("generate_source_crosswalk_config", "GenerateSourceCrosswalkConfig"),
            ("map_sedici_to_generic", "MapSediciToGeneric"),
            ("pre_dedup_sanitizer", "PreDedupSanitizer"),
            ("metadata_reconciliation", "MetadataReconciliation"),
        ]:
            monkeypatch.setattr(crosswalk_dedup_module, attr, stub(name))
        monkeypatch.setattr(crosswalk_dedup_module, "map_source_to_generic", map_source or stub("MapSourceToGeneric"))

        service = _Service(service_outcomes)
        monkeypatch.setattr("packages.bulk_import.nodes.dedup_node.deduplicator_client", lambda: service)

        def finalize(state: dict) -> dict:
            calls.append("FinalizePipeline")
            return finalize_pipeline(state)

        parent = StateGraph(State)
        parent.add_node("CrosswalkDedupSubgraph", await crosswalk_dedup_module.build_crosswalk_dedup_subgraph())
        parent.add_node("FinalizePipeline", finalize)
        parent.add_edge(START, "CrosswalkDedupSubgraph")
        parent.add_edge("CrosswalkDedupSubgraph", "FinalizePipeline")
        parent.add_edge("FinalizePipeline", END)
        graph = parent.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "h4"}}

        async def run(value: Any) -> dict:
            result = await graph.ainvoke(value, config)
            return {**graph.get_state(config).values, "__interrupt__": result.get("__interrupt__")}

        def paused_subgraph_values() -> dict:
            """Estado del subgrafo pausado (todavía no se volcó al padre)."""
            (task,) = graph.get_state(config, subgraphs=True).tasks
            return task.state.values

        run.paused_subgraph_values = paused_subgraph_values
        run.calls = calls
        run.service = service
        run.tmp_path = tmp_path
        run.state = {
            "input_source_type": "csv",
            "source_name": "test_source",
            "enrichment_enabled": False,
            "source_csv_path": str(tmp_path / "source.csv"),
            "source_crosswalk_config": str(tmp_path / "cfg.json"),
            "generic_source_csv_path": str(tmp_path / "generic_source.csv"),
            "generic_sedici_csv_path": str(tmp_path / "generic_sedici.csv"),
            "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
            "node_errors": {},
        }
        return run

    return build


def _interrupt(values: dict) -> Optional[dict]:
    interrupts = values.get("__interrupt__")
    return interrupts[0].value if interrupts else None


_DOWN = ServiceUnavailable("deduplicator", "No se pudo conectar con el deduplicador: deduplicador caído")
_HANG = object()  # el servicio no responde nunca: solo lo corta el TimeoutPolicy del nodo
# `400` de datos que el sanitizer no previó (mensaje real del backend develop)
_REJECTED = as_data_rejection(RequestRejected(
    "deduplicator",
    "Error al enviar la deduplicación: HTTP 400",
    http_status=400,
    detail='{"error": "En csv_file2 (fila 2): el campo obligatorio \'title\' no puede estar vacío."}',
))
_CANCELLED = ServiceFailed("deduplicator", "La deduplicación 7 fue cancelada.", job_id=7)


# ---------------------------------------------------------------------------
# transient
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_transient_resolved_by_retry(pipeline):
    """N0: el servicio falla una vez por la red y después responde; el flujo sigue sin errores."""
    run = await pipeline([_DOWN])

    values = await run(run.state)

    assert run.service.calls == 2
    assert run.calls[-2:] == ["MetadataReconciliation", "FinalizePipeline"]
    assert values["node_errors"] == {}
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_transient_exhausted_goes_to_review_and_retries_later(pipeline):
    """D30: tras agotar los reintentos pasa a human_recoverable; "reintentar más tarde" vuelve a Deduplicate."""
    run = await pipeline([_DOWN, _DOWN, _DOWN])

    payload = _interrupt(await run(run.state))

    assert run.service.calls == 3
    assert (payload["node"], [o["id"] for o in payload["options"]]) == (
        "ErrorReview[Deduplicate]", ["retry_later", "abort"],
    )

    values = await run(Command(resume={"option_id": "retry_later"}))

    assert run.service.calls == 4
    assert "MetadataReconciliation" in run.calls
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_node_timeout_goes_to_review_without_resubmitting(pipeline, monkeypatch):
    """
    Vence el `TimeoutPolicy` de Deduplicate: `DEDUP_JOB_TIMEOUT`, sin reintento
    automático (reintentar reenviaría el job, H7) y directo a "reintentar más tarde".
    """
    profile = profiles_module.get_profile("Deduplicate")
    monkeypatch.setitem(
        profiles_module._PROFILES, "Deduplicate",
        dataclasses.replace(profile, timeout=TimeoutPolicy(run_timeout=0.05)),
    )
    run = await pipeline([_HANG])

    payload = _interrupt(await run(run.state))

    assert run.service.calls == 1
    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert run.paused_subgraph_values()["node_errors"]["Deduplicate"].code == "DEDUP_JOB_TIMEOUT"

    values = await run(Command(resume={"option_id": "retry_later"}))

    assert run.service.calls == 2
    assert values["pipeline_status"] == "completed"


def _use_idle_timeout(monkeypatch, seconds: float) -> None:
    """`idle_timeout` corto para Deduplicate, con el mismo `refresh_on="heartbeat"` del perfil real."""
    profile = profiles_module.get_profile("Deduplicate")
    assert profile.timeout.refresh_on == "heartbeat"
    monkeypatch.setitem(
        profiles_module._PROFILES, "Deduplicate",
        dataclasses.replace(profile, timeout=TimeoutPolicy(idle_timeout=seconds, refresh_on="heartbeat")),
    )


@pytest.mark.asyncio
async def test_job_that_keeps_heartbeating_outlives_the_idle_timeout(pipeline, monkeypatch):
    """
    Deduplicate real: el job dura más que el `idle_timeout` (1,0 s contra 0,3 s) pero late en cada
    cambio de `progress`, así que el nodo no se corta. Sin tope de tiempo total.
    """
    _use_idle_timeout(monkeypatch, 0.3)
    run = await pipeline([_Ticks(ticks=10, interval=0.1)])

    values = await run(run.state)

    assert run.service.calls == 1
    assert values["node_errors"] == {}
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_job_that_stops_heartbeating_is_cut_by_the_idle_timeout(pipeline, monkeypatch):
    """Late 3 veces y se cuelga: a los 0,3 s sin latidos vence el `idle_timeout` y queda `DEDUP_JOB_TIMEOUT`."""
    _use_idle_timeout(monkeypatch, 0.3)
    run = await pipeline([_Ticks(ticks=3, interval=0.1, then_hang=True)])

    payload = _interrupt(await run(run.state))

    assert run.service.calls == 1                      # el timeout no se reintenta (reenviaría el job)
    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert run.paused_subgraph_values()["node_errors"]["Deduplicate"].code == "DEDUP_JOB_TIMEOUT"


# ---------------------------------------------------------------------------
# human_recoverable: CSV rechazado y job fallido (sin agente de N1)
# ---------------------------------------------------------------------------

def _manual_csv(run, content: str = _GENERIC_CSV) -> str:
    path = run.tmp_path / "manual.csv"
    path.write_text(content, encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_rejected_csv_goes_to_review_and_manual_csv_resolves(pipeline):
    """Un `400` de datos va directo a ErrorReview, que muestra la fila; un CSV manual válido lo resuelve."""
    run = await pipeline([_REJECTED])

    values = await run(run.state)
    payload = _interrupt(values)

    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert [o["id"] for o in payload["options"]] == ["provide_manual_csv", "abort"]
    blocks = {block["title"]: block for block in payload["evidence"]}
    assert blocks["Rechazo del Deduplicador"]["items"]["Archivo"] == "ítems a importar (csv_file2)"
    assert ["title", "Otro"] in blocks["Fila 2 tal como se envió"]["rows"]
    err = run.paused_subgraph_values()["node_errors"]["Deduplicate"]
    assert (err.code, err.category, err.escalations) == ("DEDUP_DATA_REJECTED", ErrorCategory.HUMAN_RECOVERABLE, ())

    values = await run(Command(resume={"option_id": "provide_manual_csv", "values": {"csv_path": _manual_csv(run)}}))

    assert run.service.calls == 2  # un rechazo no se reintenta en N0
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_invalid_manual_csv_is_asked_again_without_calling_the_service(pipeline):
    run = await pipeline([_REJECTED])
    await run(run.state)

    wrong_ids = _GENERIC_CSV.replace("\n2,", "\n99,")
    payload = _interrupt(await run(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": _manual_csv(run, wrong_ids)},
    })))
    assert "mismos 'id'" in payload["feedback"]

    empty_title = _GENERIC_CSV.replace("Otro", "")
    payload = _interrupt(await run(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": _manual_csv(run, empty_title)},
    })))
    assert "no puede estar vacío" in payload["feedback"]
    assert run.service.calls == 1


@pytest.mark.asyncio
async def test_operator_is_asked_again_when_the_fix_is_not_enough(pipeline):
    """B4/B5: si Deduplicate vuelve a fallar después del CSV manual, se vuelve a preguntar al operador."""
    run = await pipeline([_REJECTED, _REJECTED])

    await run(run.state)
    payload = _interrupt(await run(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": _manual_csv(run)},
    })))

    assert payload["node"] == "ErrorReview[Deduplicate]"

    values = await run(Command(resume={"option_id": "abort"}))

    assert (values["termination"]["kind"], values["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert values["pipeline_status"] == "failed"
    assert "MetadataReconciliation" not in run.calls


@pytest.mark.asyncio
async def test_cancelled_job_offers_retry_later(pipeline):
    """Un job cancelado (o FAILED, o un 500) no es un problema de datos: se ofrece reintentar más tarde."""
    run = await pipeline([_CANCELLED])

    payload = _interrupt(await run(run.state))

    assert [o["id"] for o in payload["options"]] == ["retry_later", "abort"]
    values = await run(Command(resume={"option_id": "retry_later"}))
    assert run.service.calls == 2
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_auth_rejection_ends_without_review(pipeline):
    run = await pipeline([AuthRejected("deduplicator", "Error de autenticación en el deduplicador: HTTP 401", http_status=401)])

    values = await run(run.state)

    assert _interrupt(values) is None
    assert (values["termination"]["kind"], values["termination"]["code"]) == ("fatal", "DEDUP_AUTH_REJECTED")
    assert "MetadataReconciliation" not in run.calls


# ---------------------------------------------------------------------------
# Sin resolver, inesperado y varios errores abiertos
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_crosswalk_outage_goes_to_review_and_retries(pipeline, monkeypatch):
    """H6: con el crosswalk caído el nodo agota sus reintentos, pausa en su ErrorReview y se puede reintentar."""
    client = AsyncMock()
    client.run_crosswalk.side_effect = ServiceUnavailable("crosswalk", "No se pudo conectar con el servicio de crosswalk")
    monkeypatch.setattr("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client", lambda: client)
    from packages.bulk_import.nodes.crosswalk_nodes import map_source_to_generic

    run = await pipeline([], map_source=map_source_to_generic)
    payload = _interrupt(await run(run.state))

    assert client.run_crosswalk.call_count == 3
    assert (payload["node"], [o["id"] for o in payload["options"]]) == (
        "ErrorReview[MapSourceToGeneric]", ["retry_later", "abort"],
    )

    values = await run(Command(resume={"option_id": "abort"}))

    assert run.service.calls == 0  # nunca llega a Deduplicate
    assert (values["termination"]["kind"], values["termination"]["cause"].code) == (
        "human_abort", "CROSSWALK_SERVICE_UNAVAILABLE",
    )


@pytest.mark.asyncio
async def test_unexpected_exception_propagates(pipeline):
    """D7: una excepción que nadie clasifica hace fallar la ejecución, sin ErrorContract ni FinalizePipeline."""
    run = await pipeline([KeyError("columna")])

    with pytest.raises(KeyError, match="columna"):
        await run(run.state)

    assert run.service.calls == 1
    assert "FinalizePipeline" not in run.calls


@pytest.mark.asyncio
async def test_review_attends_only_its_own_error(pipeline):
    """
    P1/D5: con otro error abierto en el estado, ErrorReview[Deduplicate] revisa solo el
    suyo, el router de Deduplicate no se confunde con el ajeno y no hay bucle. El ajeno
    llega abierto al cierre y se cierra como unresolved.
    """
    other = build_error("DSPACE_COLLECTION_NOT_FOUND", "DryRunImport", "404 previo", collection="c")
    run = await pipeline([_DOWN, _DOWN, _DOWN])

    payload = _interrupt(await run({**run.state, "node_errors": {"DryRunImport": other}}))
    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert "deduplicador caído" in payload["summary"]

    values = await run(Command(resume={"option_id": "retry_later"}))

    assert "MetadataReconciliation" in run.calls
    assert values["termination"]["code"] == "DSPACE_COLLECTION_NOT_FOUND"
    assert values["termination"]["cause"].category is ErrorCategory.UNRESOLVED


# ---------------------------------------------------------------------------
# Eventos de recuperación (D-E): el recorrido de cada error queda en el estado
# ---------------------------------------------------------------------------

def _trail(values: dict) -> list[tuple]:
    return [(e.node, e.code, e.level, e.outcome) for e in values.get("recovery_events") or []]


@pytest.mark.asyncio
async def test_retry_policy_success_is_a_level_0_resolution(pipeline):
    """El nodo sale bien en el intento 2: un solo evento N0 `resolved`, sin duplicarse al volver al padre."""
    run = await pipeline([_DOWN])

    values = await run({**run.state, "workspace_dir": str(run.tmp_path)})

    assert _trail(values) == [("Deduplicate", None, 0, "resolved")]
    assert values["recovery_events"][0].attempts == 2
    metrics = json.loads((run.tmp_path / "error_metrics.json").read_text(encoding="utf-8"))
    assert metrics["pipeline_status"] == "completed"
    assert (metrics["summary"]["occurrences"], metrics["summary"]["transient_absorbed_rate"]) == (1, 1.0)


@pytest.mark.asyncio
async def test_exhausted_transient_records_the_whole_recovery(pipeline):
    """N0 agotado → reportado al operador → reintenta → el nodo sale bien (N2 `resolved` con su duración)."""
    run = await pipeline([_DOWN, _DOWN, _DOWN])
    await run(run.state)

    values = await run(Command(resume={"option_id": "retry_later"}))

    code = values["recovery_events"][0].code
    assert _trail(values) == [
        ("Deduplicate", code, 0, "escalated"),
        ("Deduplicate", code, 2, "reported"),
        ("Deduplicate", code, 2, "retried"),
        ("Deduplicate", code, 2, "resolved"),
    ]
    resolved = values["recovery_events"][-1]
    assert resolved.duration_s is not None and resolved.duration_s >= 0


@pytest.mark.asyncio
async def test_fatal_error_is_a_level_3_event(pipeline):
    run = await pipeline([AuthRejected("deduplicator", "Error de autenticación en el deduplicador: HTTP 401", http_status=401)])

    values = await run(run.state)

    assert _trail(values) == [("Deduplicate", "DEDUP_AUTH_REJECTED", 3, "fatal")]
