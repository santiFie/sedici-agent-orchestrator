"""
Runner de importaciones contra PostgreSQL real (apps/worker/pipeline_runner.py).

Ejercita lo que no se puede probar sin base: el checkpointer en el schema
`langgraph`, la pausa en un HITL dentro de un subgrafo y su registro en
`approval_requests`, la reanudación en otro "job", «Retomar» después de una
falla, también dentro de `ImportToDspace`. El grafo es de prueba (sin LLM, DSpace ni deduplicador).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import psycopg
from langgraph.graph import END, START, StateGraph
from typing_extensions import NotRequired

from apps.worker.pipeline_runner import run_segment
from packages.bulk_import.state import State
from packages.bulk_import.utils.hitl import HitlOption, HitlRequest, ask_human
from packages.platform.approvals import service as approvals
from packages.platform.config import get_settings
from packages.platform.approvals.models import ApprovalStatus
from packages.platform.db.session import session_scope
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunEventType, RunStatus

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

STEPS = ["Work", "ImportToDspace", "FinalizePipeline"]


def _fake_graph(*, fail_once_in: str | None = None, mark_interrupted_in: str | None = None):
    """
    Grafo de prueba con la forma del real: un subgrafo con un HITL y un cierre
    que fija `pipeline_status`. `fail_once_in` hace fallar ese nodo la primera vez.
    """
    calls: dict[str, int] = {}

    def work(state: dict) -> dict:
        if mark_interrupted_in == "Work":
            # Simula a detect_orphan_runs marcando el run mientras el tramo sigue vivo
            with psycopg.connect(get_settings().psycopg_conninfo) as conn:
                conn.execute("UPDATE app.runs SET status = 'interrupted', resumable = true WHERE status = 'running'"
                             " AND id = %s", (state["_run_id"],))
        return {"node_errors": {}}

    def approve(state: dict) -> dict:
        response = ask_human(HitlRequest(
            kind="approve_import", node="ApproveImport", title="Aprobar", summary="¿Importar?",
            options=[HitlOption(id="approve", label="Sí"), HitlOption(id="reject", label="No")],
        ))
        if response.option_id == "reject":
            return {"termination": {"kind": "human_abort", "code": "X", "phase": "Export",
                                    "node": "ApproveImport", "message": "Rechazada"}}
        return {}

    def maybe_fail(name: str):
        def node(state: dict) -> dict:
            calls[name] = calls.get(name, 0) + 1
            if name == fail_once_in and calls[name] == 1:
                raise RuntimeError(f"falla simulada en {name}")
            return {}
        return node

    def finalize(state: dict) -> dict:
        termination = state.get("termination")
        return {"pipeline_status": "failed" if termination else "completed"}

    class TestState(State):
        _run_id: NotRequired[str]

    async def factory(checkpointer: Any):
        export = StateGraph(TestState)
        export.add_node("ApproveImport", approve)
        export.add_node("ImportToDspace", maybe_fail("ImportToDspace"))
        export.add_edge(START, "ApproveImport")
        export.add_edge("ApproveImport", "ImportToDspace")
        export.add_edge("ImportToDspace", END)
        graph = StateGraph(TestState)
        graph.add_node("Work", maybe_fail("Work") if fail_once_in == "Work" else work)
        graph.add_node("ExportSubgraph", export.compile(name="ExportSubgraph"))
        graph.add_node("FinalizePipeline", finalize)
        graph.add_edge(START, "Work")
        graph.add_edge("Work", "ExportSubgraph")
        graph.add_edge("ExportSubgraph", "FinalizePipeline")
        graph.add_edge("FinalizePipeline", END)
        return graph.compile(checkpointer=checkpointer)

    return factory


async def _segment(run_id: uuid.UUID, user_id: uuid.UUID, store, factory, *, start: bool, resume=None) -> None:
    await run_segment(
        str(run_id), str(user_id), resume=resume, start=start, graph_factory=factory, step_names=STEPS, store=store
    )


async def _state(run_id: uuid.UUID):
    async with session_scope() as session:
        run = await runs.get_run(session, run_id)
        events = await runs.list_events(session, run_id)
        pending = [a for a in await approvals.list_for_run(session, run_id)]
    return run, events, pending


async def _answer(run_id: uuid.UUID, user_id: uuid.UUID, option_id: str) -> dict:
    """Lo que hace la api al resolver: marcar la solicitud y volver a poner el run en cola."""
    async with session_scope() as session:
        approval = next(a for a in await approvals.list_for_run(session, run_id) if a.status == ApprovalStatus.PENDING)
        response = {"option_id": option_id, "values": {}}
        assert await approvals.resolve(session, approval, resolved_by=user_id, response=response)
        await runs.requeue(session, await runs.get_run(session, run_id), reason="test")
        return {approval.interrupt_id: response}


async def test_pause_in_subgraph_then_resume_to_success(make_import_run, user, store):
    factory = _fake_graph()
    run = await make_import_run()

    await _segment(run.id, user.id, store, factory, start=True)
    paused, events, pending = await _state(run.id)
    assert paused.status == RunStatus.WAITING_APPROVAL
    assert [a.kind for a in pending] == ["approve_import"]
    assert pending[0].required_permission == "hitl:approve_import"
    progress = [e.payload for e in events if e.type == RunEventType.PROGRESS]
    assert progress[0]["node"] == "Work" and progress[0]["step"] == 1
    assert any(e.type == RunEventType.APPROVAL for e in events)
    assert store.paths(run.id).work.exists()

    resume = await _answer(run.id, user.id, "approve")
    await _segment(run.id, user.id, store, factory, start=False, resume=resume)
    done, events, _ = await _state(run.id)
    assert done.status == RunStatus.SUCCEEDED
    assert events[-2].type == RunEventType.RESULT and events[-2].payload["outcome"] == "completed"
    # Los efímeros se borran al terminar bien (D8)
    assert not store.paths(run.id).work.exists()


async def test_rejecting_the_approval_cancels_the_run(make_import_run, user, store):
    factory = _fake_graph()
    run = await make_import_run()
    await _segment(run.id, user.id, store, factory, start=True)
    resume = await _answer(run.id, user.id, "reject")
    await _segment(run.id, user.id, store, factory, start=False, resume=resume)
    done, _, _ = await _state(run.id)
    assert done.status == RunStatus.CANCELLED and done.error == "Rechazada"


async def test_failed_node_can_be_resumed_from_checkpoint(make_import_run, user, store):
    factory = _fake_graph(fail_once_in="Work")
    run = await make_import_run()

    with pytest.raises(RuntimeError):
        await _segment(run.id, user.id, store, factory, start=True)
    failed, _, pending = await _state(run.id)
    assert failed.status == RunStatus.FAILED and failed.resumable
    assert "Work" in failed.error
    assert pending == []  # N1: ninguna solicitud fantasma

    async with session_scope() as session:
        await runs.requeue(session, await runs.get_run(session, run.id), reason="Retomar")
    await _segment(run.id, user.id, store, factory, start=False, resume=None)
    resumed, _, pending = await _state(run.id)
    assert resumed.status == RunStatus.WAITING_APPROVAL
    assert len(pending) == 1


async def test_failure_inside_import_to_dspace_can_be_resumed(make_import_run, user, store):
    factory = _fake_graph(fail_once_in="ImportToDspace")
    run = await make_import_run()
    await _segment(run.id, user.id, store, factory, start=True)
    resume = await _answer(run.id, user.id, "approve")

    with pytest.raises(RuntimeError):
        await _segment(run.id, user.id, store, factory, start=False, resume=resume)
    failed, _, pending = await _state(run.id)
    assert failed.status == RunStatus.FAILED
    assert failed.resumable  # el nodo real no reenvía un lote ya enviado (spec 020, D8)
    assert "ImportToDspace" in failed.error
    # `work/` guarda el registro de envío: sin él, retomar importaría dos veces
    assert store.paths(run.id).work.exists()
    # El HITL ya respondido no reaparece como pendiente (N1)
    assert all(a.status != ApprovalStatus.PENDING for a in pending)

    async with session_scope() as session:
        await runs.requeue(session, await runs.get_run(session, run.id), reason="Retomar")
    await _segment(run.id, user.id, store, factory, start=False, resume=None)
    done, _, _ = await _state(run.id)
    assert done.status == RunStatus.SUCCEEDED


async def test_job_for_a_run_that_is_not_queued_is_discarded(make_import_run, user, store):
    factory = _fake_graph()
    run = await make_import_run()
    async with session_scope() as session:
        target = await runs.get_run(session, run.id)
        await runs.cancel_run(session, target, "cancelado antes de empezar")
    await _segment(run.id, user.id, store, factory, start=True)
    after, _, _ = await _state(run.id)
    assert after.status == RunStatus.CANCELLED


async def test_segment_does_not_overwrite_a_run_closed_by_another_process(make_import_run, user, store, monkeypatch):
    """
    Si detect_orphan_runs marca el run `interrupted` mientras el tramo sigue vivo
    (por ejemplo, un nodo bloqueó los heartbeats), el tramo no pisa ese estado al
    terminar y «Retomar» continúa desde el checkpoint.
    """
    import packages.platform.imports as imports_module

    run = await make_import_run()
    original = imports_module.build_graph_input
    monkeypatch.setattr(
        "apps.worker.pipeline_runner.build_graph_input",
        lambda run_input, paths: {**original(run_input, paths), "_run_id": str(run.id)},
    )
    await _segment(run.id, user.id, store, _fake_graph(mark_interrupted_in="Work"), start=True)
    after, events, pending = await _state(run.id)
    assert after.status == RunStatus.INTERRUPTED
    assert pending == []  # la pausa no se registró: el run ya no era de este tramo
    assert "lo cerró otro proceso" in events[-1].payload["message"]

    async with session_scope() as session:
        await runs.requeue(session, await runs.get_run(session, run.id), reason="Retomar")
    await _segment(run.id, user.id, store, _fake_graph(), start=False, resume=None)
    resumed, _, pending = await _state(run.id)
    assert resumed.status == RunStatus.WAITING_APPROVAL
    assert [a.kind for a in pending] == ["approve_import"]


async def test_resume_after_failed_hitl_delivery_reuses_resolved_response(make_import_run, user, store):
    """
    Si el usuario respondió un HITL pero falló el encolado o el worker antes de que
    LangGraph avanzara el checkpoint, «Retomar» (resume=None) recupera la respuesta
    guardada en `approval_requests` en lugar de re-emitir el mismo interrupt_id.
    """
    factory = _fake_graph()
    run = await make_import_run()
    await _segment(run.id, user.id, store, factory, start=True)

    # La API marcó la solicitud `resolved`, pero falló antes de que el grafo avanzara
    await _answer(run.id, user.id, "approve")
    async with session_scope() as session:
        await runs.fail_run(session, await runs.get_run(session, run.id), "No se pudo encolar", resumable=True)

    # El usuario pulsa «Retomar»: resume=None
    async with session_scope() as session:
        await runs.requeue(session, await runs.get_run(session, run.id), reason="Retomar")
    await _segment(run.id, user.id, store, factory, start=False, resume=None)
    done, _, _ = await _state(run.id)
    assert done.status == RunStatus.SUCCEEDED


async def test_resume_when_start_failed_before_first_checkpoint(make_import_run, user, store):
    """Si el primer tramo falla antes de escribir el primer checkpoint, «Retomar» arma el input inicial."""
    real_factory = _fake_graph()
    attempts = 0

    async def flaky_factory(checkpointer):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("falla antes del primer checkpoint")
        return await real_factory(checkpointer)

    run = await make_import_run()
    with pytest.raises(RuntimeError):
        await _segment(run.id, user.id, store, flaky_factory, start=True)
    failed, _, _ = await _state(run.id)
    assert failed.status == RunStatus.FAILED and failed.resumable

    async with session_scope() as session:
        await runs.requeue(session, await runs.get_run(session, run.id), reason="Retomar")
    await _segment(run.id, user.id, store, flaky_factory, start=False, resume=None)
    resumed, _, pending = await _state(run.id)
    assert resumed.status == RunStatus.WAITING_APPROVAL
    assert [a.kind for a in pending] == ["approve_import"]


async def test_post_stream_db_error_marks_run_failed(make_import_run, user, store, monkeypatch):
    """Un error al cerrar el tramo tras el stream deja el run en `failed`, nunca trabado en `running`."""
    async def boom(*args, **kwargs):
        raise RuntimeError("error de base al registrar aprobación")

    monkeypatch.setattr(approvals, "create_pending", boom)
    run = await make_import_run()
    with pytest.raises(RuntimeError, match="registrar aprobación"):
        await _segment(run.id, user.id, store, _fake_graph(), start=True)
    failed, _, _ = await _state(run.id)
    assert failed.status == RunStatus.FAILED and failed.resumable
    assert "registrar aprobación" in failed.error


def _graph_with_handled_error():
    """
    Grafo con un nodo que lanza una excepción y un `error_handler` que la traduce (spec 015).

    LangGraph ejecuta el handler como la tarea `__error_handler__Work`: el runner tiene que
    informarla como el fin de `Work`, con su `node_error` y sus pasos de recuperación.
    """
    from langgraph.errors import NodeError
    from langgraph.types import Command

    from packages.bulk_import.errors.contract import ErrorCategory, ErrorContract
    from packages.bulk_import.errors.recovery import RecoveryEvent

    def work(state: dict) -> dict:
        raise RuntimeError("el deduplicador no responde")

    def handler(state: dict, error: NodeError) -> Command:
        err = ErrorContract(
            node="Work", code="DEDUP_SERVICE_UNAVAILABLE", category=ErrorCategory.HUMAN_RECOVERABLE,
            message="El deduplicador no respondió después de los reintentos.", context={"detail": "/data/x.csv"},
        )
        events = [
            RecoveryEvent(node="Work", level=0, outcome="escalated", code=err.code),
            RecoveryEvent(node="Work", level=2, outcome="reported", code=err.code),
        ]
        return Command(update={"node_errors": {"Work": err}, "recovery_events": events}, goto="FinalizePipeline")

    def finalize(state: dict) -> dict:
        return {"pipeline_status": "failed"}

    async def factory(checkpointer: Any):
        graph = StateGraph(State)
        graph.add_node("Work", work, error_handler=handler)
        graph.add_node("FinalizePipeline", finalize)
        graph.add_edge(START, "Work")
        graph.add_edge("Work", "FinalizePipeline")
        graph.add_edge("FinalizePipeline", END)
        return graph.compile(checkpointer=checkpointer)

    return factory


async def test_handled_error_reaches_the_run_log(make_import_run, user, store):
    run = await make_import_run()
    await _segment(run.id, user.id, store, _graph_with_handled_error(), start=True)
    done, events, _ = await _state(run.id)

    progress = next(e.payload for e in events if e.type == RunEventType.PROGRESS and e.payload["node"] == "Work")
    assert progress["step"] == 1
    assert progress["node_error"] == {
        "code": "DEDUP_SERVICE_UNAVAILABLE", "category": "human_recoverable",
        "message": "El deduplicador no respondió después de los reintentos.",
    }
    recovery = [e.payload for e in events if e.type == RunEventType.RECOVERY]
    # `reported` no genera evento: ya está en el progress
    assert [(r["node"], r["level"], r["outcome"], r["count"]) for r in recovery] == [("Work", 0, "escalated", 1)]
    assert "/data/x.csv" not in str([e.payload for e in events])
    # El grafo llegó al final: el run se cierra por el estado final, no por una excepción del nodo
    assert done.status == RunStatus.FAILED and "Falló el nodo Work" not in (done.error or "")
