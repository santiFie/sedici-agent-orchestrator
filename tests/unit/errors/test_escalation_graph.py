"""
Tests de escalamiento de H4 con el grafo compilado (D19, §6 del plan).

Usan el `CrosswalkDedupSubgraph` real (perfiles, `RetryPolicy`, `error_handler`,
router, agente y `ErrorReview[Deduplicate]`) dentro de un grafo padre con
`InMemorySaver` y `FinalizePipeline`, que es lo que ve el pipeline. Los nodos
anteriores a `Deduplicate` y `MetadataReconciliation` son stubs; el servicio de
deduplicación, el LLM del agente y la memoria episódica son dobles. Las esperas
de la `RetryPolicy` se reducen para que los reintentos no demoren el test.

El camino `human_recoverable` con `retry`/`change_collection` y el `abort` del
destino en DSpace están en test_dspace_import_flow.py.
"""

from __future__ import annotations

import asyncio
import dataclasses

from types import MappingProxyType
from typing import Any, Callable, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy, TimeoutPolicy

import core.agent.dedup_recovery.agent as agent_module
import core.agent.dedup_recovery.handlers as handlers_module
import core.errors.profiles as profiles_module
import core.subgraphs.crosswalk_dedup as crosswalk_dedup_module
from core.agent.dedup_recovery.models import RecoveryDecision, StrategyResult
from core.clients.deduplicator_client import DeduplicatorApiError
from core.errors.contract import ErrorCategory
from core.errors.report import build_error
from core.errors.transient import is_transient
from core.nodes.termination_node import finalize_pipeline
from core.state import State

_FAST_RETRY = RetryPolicy(max_attempts=3, initial_interval=0.001, jitter=False, retry_on=is_transient)
_DEDUP_CSV = b"id_document1,id_document2,similarity\n1,2,0.05\n"


def _decision(confidence: str) -> RecoveryDecision:
    """`high` se autorrepara; `medium` va al operador."""
    return RecoveryDecision(
        diagnosis="Meses en inglés en la columna date",
        confidence=confidence,
        is_ambiguous=False,
        strategy="value_mapping",
        target_column="date",
        mapping_rules={"June": "06"},
        reasoning="Mapeo simple",
    )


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
    Devuelve `build(service_outcomes, decision=None, map_source=None)`, que arma el
    grafo y retorna `run(value)` para invocar o reanudar el mismo thread.
    `run.calls` registra los stubs ejecutados y `run.service` el deduplicador.
    """
    monkeypatch.setattr(profiles_module, "RETRY_POLICIES", MappingProxyType({
        kind: (_FAST_RETRY if policy is not None else None)
        for kind, policy in profiles_module.RETRY_POLICIES.items()
    }))
    monkeypatch.setattr(agent_module, "retrieve_relevant_episodes", lambda **_: [])
    monkeypatch.setattr(agent_module, "persist_success_episode", MagicMock())
    monkeypatch.setattr(handlers_module, "persist_success_episode", MagicMock())
    monkeypatch.setattr(RecoveryDecision, "execute", lambda self, path: StrategyResult(status="ok", modified_count=1))
    tx = MagicMock()
    tx.validate.return_value = MagicMock(is_valid=True, errors=[])
    transaction = MagicMock()
    transaction.return_value.__enter__.return_value = tx
    monkeypatch.setattr(agent_module, "CsvTransaction", transaction)

    async def build(
        service_outcomes: list[Any],
        decision: Optional[RecoveryDecision] = None,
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
        monkeypatch.setattr("core.nodes.dedup_node.DeduplicatorClient", lambda: service)
        llm = AsyncMock(return_value=decision or _decision("high"))
        monkeypatch.setattr(agent_module, "invoke_recovery_agent", llm)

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
        run.llm = llm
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


_DOWN = httpx.ConnectError("deduplicador caído")
_HANG = object()  # el servicio no responde nunca: solo lo corta el TimeoutPolicy del nodo
_REJECTED = DeduplicatorApiError("falló en el servidor: invalid literal for int(): 'June'", job_id=7, detail="'June'")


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
    run.llm.assert_not_called()  # un error de red no va al agente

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
    run.llm.assert_not_called()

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
    run.llm.assert_not_called()


# ---------------------------------------------------------------------------
# agent_recoverable
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_agent_recoverable_resolved_by_agent(pipeline):
    """N1: el servicio rechaza los datos, el agente los repara y Deduplicate se reintenta con éxito."""
    run = await pipeline([_REJECTED], decision=_decision("high"))

    values = await run(run.state)

    assert run.service.calls == 2  # un rechazo no se reintenta en N0
    assert run.llm.call_count == 1
    assert values["recovery_attempts"] == {"Deduplicate": 1}
    assert values["node_errors"] == {}
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_agent_recoverable_escalates_to_human(pipeline):
    """N1 → N2: el agente no puede autorreparar; el operador ve su propuesta y la acepta."""
    run = await pipeline([_REJECTED], decision=_decision("medium"))

    values = await run(run.state)
    payload = _interrupt(values)

    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert [o["id"] for o in payload["options"]] == ["accept_proposal", "provide_manual_csv", "abort"]
    assert any(block["title"] == "Diagnóstico del agente" for block in payload["evidence"])
    err = run.paused_subgraph_values()["node_errors"]["Deduplicate"]
    assert [(s.from_category, s.to_category, s.reason) for s in err.escalations] == [
        (ErrorCategory.AGENT_RECOVERABLE, ErrorCategory.HUMAN_RECOVERABLE, "agent_failed"),
    ]

    values = await run(Command(resume={"option_id": "accept_proposal"}))

    assert run.service.calls == 2
    assert run.llm.call_count == 1
    assert values["pipeline_status"] == "completed"


@pytest.mark.asyncio
async def test_operator_is_asked_again_when_the_fix_is_not_enough(pipeline):
    """B4/B5: si Deduplicate vuelve a fallar con el agente agotado, se vuelve a preguntar al operador."""
    run = await pipeline([_REJECTED, _REJECTED], decision=_decision("medium"))

    await run(run.state)
    payload = _interrupt(await run(Command(resume={"option_id": "accept_proposal"})))

    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert run.llm.call_count == 1  # el agente no se vuelve a llamar: su presupuesto es 1

    values = await run(Command(resume={"option_id": "abort"}))

    assert (values["termination"]["kind"], values["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert values["pipeline_status"] == "failed"
    assert "MetadataReconciliation" not in run.calls


# ---------------------------------------------------------------------------
# Sin resolver, inesperado y varios errores abiertos
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unresolved_error_closes_with_its_code(pipeline, monkeypatch):
    """Un error abierto sin revisión llega al final de la fase y se cierra como unresolved con su code (D4)."""
    client = AsyncMock()
    client.run_crosswalk.side_effect = httpx.ConnectError("crosswalk caído")
    monkeypatch.setattr("core.nodes.crosswalk_nodes.CrosswalkClient", lambda: client)
    from core.nodes.crosswalk_nodes import map_source_to_generic

    run = await pipeline([], map_source=map_source_to_generic)
    values = await run(run.state)

    assert client.run_crosswalk.call_count == 3
    assert run.calls == ["GenerateSourceCrosswalkConfig", "FinalizePipeline"]
    termination = values["termination"]
    assert (termination["kind"], termination["code"], termination["node"]) == (
        "fatal", "CROSSWALK_SERVICE_UNAVAILABLE", "MapSourceToGeneric",
    )
    assert [s.reason for s in termination["cause"].escalations] == ["retries_exhausted", "phase_ended_open"]
    assert termination["cause"].category is ErrorCategory.UNRESOLVED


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
    other = build_error("DSPACE_AUTH_REJECTED", "DryRunImport", "401 previo", collection="c")
    run = await pipeline([_DOWN, _DOWN, _DOWN])

    payload = _interrupt(await run({**run.state, "node_errors": {"DryRunImport": other}}))
    assert payload["node"] == "ErrorReview[Deduplicate]"
    assert "deduplicador caído" in payload["summary"]

    values = await run(Command(resume={"option_id": "retry_later"}))

    assert "MetadataReconciliation" in run.calls
    assert values["termination"]["code"] == "DSPACE_AUTH_REJECTED"
    assert values["termination"]["cause"].category is ErrorCategory.UNRESOLVED
