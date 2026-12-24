"""Traducción del stream del grafo a eventos del run (apps/worker/pipeline_events.py, D12 y N1)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from apps.worker.pipeline_events import (
    MAX_LOG_EVENTS_PER_SEGMENT,
    MAX_LOG_LENGTH,
    ROOT_PHASE,
    RunLogCollector,
    SegmentTracker,
    error_summary,
    handled_node,
    is_leaf_node,
    leaf_interrupt_ids,
    phase_of,
    progress_payload,
    recovery_payloads,
    root_interrupts,
)
from packages.platform.runs.models import RunEventType

STEPS = ["SetupWorkspace", "Deduplicate", "ImportToDspace", "FinalizePipeline"]


def test_subgraphs_are_not_reported_as_nodes():
    assert not is_leaf_node("CrosswalkDedupSubgraph")
    assert not is_leaf_node("__start__")
    assert is_leaf_node("Deduplicate")


def test_phase_is_the_innermost_known_subgraph():
    assert phase_of(()) == ROOT_PHASE
    assert phase_of(("IngestSubgraph:abc",)) == "Ingesta"
    assert phase_of(("CrosswalkDedupSubgraph:a", "EnrichmentSubgraph:b")) == "Enriquecimiento"


def test_progress_payload_has_step_and_never_the_state():
    payload = progress_payload(
        name="Deduplicate",
        namespace=("CrosswalkDedupSubgraph:a",),
        duration_ms=1234,
        result={"dedup_output_csv_path": "/data/x.csv", "node_errors": {}},
        step_names=STEPS,
    )
    assert payload["step"] == 2 and payload["total"] == 4
    assert payload["phase"] == "Crosswalk y deduplicación"
    assert payload["duration_ms"] == 1234
    assert "node_error" not in payload
    assert "/data/x.csv" not in str(payload)


def test_nodes_outside_pipeline_steps_have_no_step():
    payload = progress_payload(name="SeparatorRegexReview", namespace=(), duration_ms=5, result=None, step_names=STEPS)
    assert payload["step"] is None


class FakeModel:
    """Doble de un modelo pydantic del pipeline (ErrorContract, RecoveryEvent): no se importa packages.bulk_import (D2)."""

    def __init__(self, **data):
        self._data = data

    def model_dump(self, mode: str = "python") -> dict:
        assert mode == "json"
        return dict(self._data)


def _error(**overrides) -> FakeModel:
    data = {
        "node": "Deduplicate", "code": "DEDUP_DATA_REJECTED", "category": "human_recoverable",
        "message": "El deduplicador rechazó el CSV.", "context": {"detail": "/data/secreto.csv"},
        "escalations": [{"by": "error_handler"}], "occurred_at": "2026-12-21T10:00:00Z",
    }
    return FakeModel(**{**data, **overrides})


def test_node_error_of_the_node_is_reported_as_code_category_and_message():
    payload = progress_payload(
        name="Deduplicate", namespace=(), duration_ms=1,
        result={"node_errors": {"Deduplicate": _error(), "Otro": _error(node="Otro")}}, step_names=STEPS,
    )
    assert payload["node_error"] == {
        "code": "DEDUP_DATA_REJECTED", "category": "human_recoverable", "message": "El deduplicador rechazó el CSV.",
    }
    # Ni el context ni los escalamientos llegan al evento (D12.2)
    assert "secreto" not in str(payload) and "escalations" not in str(payload)


def test_error_summary_accepts_dicts_and_partial_errors():
    assert error_summary({"code": "X", "category": "fatal", "message": "m", "context": {"a": 1}}) == {
        "code": "X", "category": "fatal", "message": "m",
    }
    # Un error al que le faltan campos muestra lo que tiene y no falla
    assert error_summary({"code": "X"}) == {"code": "X"}
    assert error_summary(None) is None


def test_error_summary_truncates_long_messages():
    summary = error_summary(_error(message="x" * (MAX_LOG_LENGTH + 50)))
    assert len(summary["message"]) == MAX_LOG_LENGTH


# ---------------------------------------------------------------------------
# Eventos de recuperación (spec 015)
# ---------------------------------------------------------------------------

def _event(id: str, outcome: str, *, node: str = "PDFIngest", level: int = 0, code=None, **extra) -> FakeModel:
    return FakeModel(**{"id": id, "node": node, "level": level, "outcome": outcome, "code": code,
                        "attempts": None, "duration_s": None, **extra})


def test_recovery_payloads_group_by_level_outcome_and_code():
    events = [_event(f"q{i}", "quarantined", attempts=i + 1) for i in range(12)]
    events += [_event(f"r{i}", "resolved", attempts=2) for i in range(3)]
    payloads = recovery_payloads({"recovery_events": events}, namespace=("IngestSubgraph:a",), seen_ids=set())
    assert [(p["outcome"], p["count"]) for p in payloads] == [("quarantined", 12), ("resolved", 3)]
    assert payloads[0]["attempts"] == 12  # el máximo del grupo
    assert payloads[0]["phase"] == "Ingesta" and payloads[0]["level"] == 0 and payloads[0]["node"] == "PDFIngest"
    assert "sin código" in payloads[0]["message"]


def test_recovery_payloads_skip_reported_and_keep_the_rest():
    events = [
        _event("a", "escalated", node="Deduplicate", code="DEDUP_SERVICE_UNAVAILABLE"),
        _event("b", "reported", node="Deduplicate", level=2, code="DEDUP_SERVICE_UNAVAILABLE"),
        _event("c", "retried", node="Deduplicate", level=2, code="DEDUP_SERVICE_UNAVAILABLE"),
        _event("d", "resolved", node="Deduplicate", level=2, code="DEDUP_SERVICE_UNAVAILABLE", duration_s=42.5),
    ]
    payloads = recovery_payloads({"recovery_events": events}, namespace=(), seen_ids=set())
    assert [p["outcome"] for p in payloads] == ["escalated", "retried", "resolved"]
    assert payloads[2]["duration_s"] == 42.5 and payloads[2]["count"] == 1
    assert "DEDUP_SERVICE_UNAVAILABLE" in payloads[1]["message"]


def test_recovery_payloads_never_repeat_an_event_id():
    seen: set[str] = {"a"}
    result = {"recovery_events": [_event("a", "resolved"), _event("b", "resolved"), {"id": "b", "node": "PDFIngest",
              "level": 0, "outcome": "resolved"}]}
    payloads = recovery_payloads(result, namespace=(), seen_ids=seen)
    assert [p["count"] for p in payloads] == [1]
    assert seen == {"a", "b"}


def test_recovery_payloads_without_events():
    assert recovery_payloads({}, namespace=(), seen_ids=set()) == []
    assert recovery_payloads(None, namespace=(), seen_ids=set()) == []
    assert recovery_payloads({"recovery_events": [_event("x", "reported")]}, namespace=(), seen_ids=set()) == []


def test_handled_node_recognizes_error_handler_tasks():
    assert handled_node("__error_handler__Deduplicate") == "Deduplicate"
    assert handled_node("Deduplicate") is None
    assert handled_node("__start__") is None
    # El filtro de nodos hoja no cambia: el handler se trata aparte
    assert not is_leaf_node("__error_handler__Deduplicate")


# ---------------------------------------------------------------------------
# SegmentTracker: reglas del bucle `tasks` del runner (hallazgo D2)
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, *times: float):
        self._times = list(times)

    def __call__(self) -> float:
        return self._times.pop(0)


def _start(tracker: SegmentTracker, task_id: str, name: str):
    return tracker.on_task_start({"id": task_id, "name": name, "input": {}})


def _end(tracker: SegmentTracker, task_id: str, name: str, *, namespace=(), **chunk):
    return tracker.on_task_end(namespace, {"id": task_id, "name": name, **chunk})


def test_handled_error_reports_progress_and_recovery_for_the_original_node():
    tracker = SegmentTracker(STEPS, clock=FakeClock(10.0, 12.5))
    assert _start(tracker, "1", "Deduplicate") == "Deduplicate"
    assert _end(tracker, "1", "Deduplicate", result={}, error=ValueError("caído")) == []
    assert tracker.failed_node == "Deduplicate"

    result = {
        "node_errors": {"Deduplicate": _error(code="DEDUP_SERVICE_UNAVAILABLE")},
        "recovery_events": [
            _event("e1", "escalated", node="Deduplicate", code="DEDUP_SERVICE_UNAVAILABLE"),
            _event("e2", "reported", node="Deduplicate", level=2, code="DEDUP_SERVICE_UNAVAILABLE"),
        ],
    }
    events = _end(tracker, "2", "__error_handler__Deduplicate", result=result, error=None)
    assert [event_type for event_type, _ in events] == [RunEventType.PROGRESS, RunEventType.RECOVERY]
    progress, recovery = events[0][1], events[1][1]
    assert progress["node"] == "Deduplicate" and progress["step"] == 2 and progress["duration_ms"] == 2500
    assert progress["node_error"]["code"] == "DEDUP_SERVICE_UNAVAILABLE"
    assert recovery["outcome"] == "escalated"
    assert tracker.failed_node is None


def test_failing_error_handler_keeps_the_failed_node():
    tracker = SegmentTracker(STEPS, clock=FakeClock(0.0, 1.0))
    _start(tracker, "1", "Deduplicate")
    _end(tracker, "1", "Deduplicate", result={}, error=ValueError("x"))
    assert _end(tracker, "2", "__error_handler__Deduplicate", result={}, error=ValueError("x")) == []
    assert tracker.failed_node == "Deduplicate"


def test_successful_node_reports_progress_then_recovery():
    tracker = SegmentTracker(STEPS, clock=FakeClock(0.0, 0.2, 1.0, 1.1))
    _start(tracker, "1", "SetupWorkspace")
    assert [t for t, _ in _end(tracker, "1", "SetupWorkspace", result={"workspace_dir": "/x"})] == [RunEventType.PROGRESS]
    _start(tracker, "2", "Deduplicate")
    result = {"recovery_events": [_event("r", "resolved", node="Deduplicate", level=2, code="X", duration_s=3.0)]}
    assert [t for t, _ in _end(tracker, "2", "Deduplicate", result=result)] == [RunEventType.PROGRESS, RunEventType.RECOVERY]


def test_tracker_does_not_repeat_events_within_the_segment():
    tracker = SegmentTracker(STEPS, clock=FakeClock(0.0, 1.0, 2.0, 3.0))
    result = {"recovery_events": [_event("same", "resolved", node="Deduplicate")]}
    _start(tracker, "1", "Deduplicate")
    assert len(_end(tracker, "1", "Deduplicate", result=result)) == 2
    _start(tracker, "2", "Deduplicate")
    assert [t for t, _ in _end(tracker, "2", "Deduplicate", result=result)] == [RunEventType.PROGRESS]


def test_tracker_caps_recovery_events_and_reports_the_dropped_ones():
    tracker = SegmentTracker(STEPS, clock=FakeClock(0.0, 1.0), max_recovery_events=2)
    result = {"recovery_events": [_event(str(i), "resolved", node="Deduplicate", level=0, code=f"C{i}") for i in range(5)]}
    _start(tracker, "1", "Deduplicate")
    events = _end(tracker, "1", "Deduplicate", result=result)
    assert [t for t, _ in events].count(RunEventType.RECOVERY) == 2
    ((event_type, payload),) = tracker.closing_events()
    assert tracker.recovery_dropped == 3
    assert (event_type, payload) == (RunEventType.LOG, {
        "level": "WARNING", "message": "Se omitieron 3 eventos de recuperación de este tramo.",
    })


def test_tracker_closing_events_empty_without_drops():
    assert SegmentTracker(STEPS).closing_events() == []


def test_tracker_ignores_subgraphs_interrupts_and_internal_tasks():
    tracker = SegmentTracker(STEPS, clock=FakeClock(0.0, 1.0))
    full_state = {"recovery_events": [_event("s", "resolved")]}
    assert _start(tracker, "s", "CrosswalkDedupSubgraph") is None
    assert _end(tracker, "s", "CrosswalkDedupSubgraph", result=full_state) == []
    assert _end(tracker, "x", "__start__", result={}) == []
    _start(tracker, "h", "ApproveImport")
    assert _end(tracker, "h", "ApproveImport", result={}, interrupts=[object()]) == []
    assert tracker.current_node == "ApproveImport"


def test_progress_payload_ignores_non_dict_result():
    payload = progress_payload(
        name="Deduplicate", namespace=(), duration_ms=1,
        result=["no-dict"], step_names=STEPS,
    )
    assert payload["step"] == 2
    assert "node_error" not in payload


def test_interrupts_are_taken_only_from_the_root_namespace():
    interrupt = SimpleNamespace(id="abc", value={"kind": "approve_import"})
    chunk = {"__interrupt__": (interrupt,)}
    assert root_interrupts(("ExportSubgraph:x",), chunk) == []
    assert root_interrupts((), chunk) == [interrupt]
    assert root_interrupts((), {"Deduplicate": {}}) == []


def test_leaf_interrupt_ids_ignores_stale_root_subgraph_interrupt():
    # Subgrafo que ya avanzó (sin interrupts hoja), aunque la tarea padre todavía muestre el viejo (N1)
    stale_root = SimpleNamespace(
        tasks=(
            SimpleNamespace(
                interrupts=(SimpleNamespace(id="old-id"),),
                state=SimpleNamespace(tasks=(SimpleNamespace(interrupts=(), state=None),)),
            ),
        )
    )
    assert leaf_interrupt_ids(stale_root) == []

    # Subgrafo realmente pausado en un HITL hoja
    paused = SimpleNamespace(
        tasks=(
            SimpleNamespace(
                interrupts=(SimpleNamespace(id="active-id"),),
                state=SimpleNamespace(
                    tasks=(SimpleNamespace(interrupts=(SimpleNamespace(id="active-id"),), state=None),)
                ),
            ),
        )
    )
    assert leaf_interrupt_ids(paused) == ["active-id"]


def test_log_collector_keeps_warnings_and_caps_the_volume():
    collector = RunLogCollector()
    logger = logging.getLogger("packages.bulk_import.test_collector")
    logger.addHandler(collector)
    try:
        logger.info("no se copia")
        logger.warning("columna %s ausente", "issn")
        assert collector.drain() == [{"level": "WARNING", "logger": "packages.bulk_import.test_collector", "message": "columna issn ausente"}]
        for i in range(MAX_LOG_EVENTS_PER_SEGMENT + 5):
            logger.error("error %d", i)
        assert len(collector.drain()) == MAX_LOG_EVENTS_PER_SEGMENT - 1
        assert collector.dropped == 6
    finally:
        logger.removeHandler(collector)


def test_service_package_loggers_are_captured():
    """
    Los clientes de `packages/clients` loguean con `getLogger(__name__)`: sus avisos (job retomado,
    backend que no responde) tienen que llegar a la bitácora del run, como los del pipeline (spec 018).
    """
    from apps.worker.pipeline_runner import CAPTURED_LOGGERS

    for name in ("packages.bulk_import.nodes.dedup_node", "packages.clients.deduplicator", "packages.transforms.saf"):
        assert any(name == prefix or name.startswith(prefix + ".") for prefix in CAPTURED_LOGGERS), name
