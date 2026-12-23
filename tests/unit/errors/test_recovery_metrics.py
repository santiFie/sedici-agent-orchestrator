"""
Tests de los eventos y las métricas de recuperación (D-E del plan de cierre, §4.11).

Cubren las funciones puras de `packages/bulk_import/errors/metrics.py`, el reducer de
`State.recovery_events`, el cierre en `FinalizePipeline` (eventos `unresolved` y
`error_metrics.json`) y el script de agregación entre lotes. Los recorridos dentro
del grafo compilado están en test_escalation_graph.py y test_ingest_nodes.py.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone

import pytest

from packages.bulk_import.errors.metrics import NO_CODE, coverage, summarize
from packages.bulk_import.errors.recovery import RecoveryEvent, merge_recovery_events, with_events
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.nodes.termination_node import build_termination, finalize_pipeline
from scripts import error_metrics_report


def _event(level: int, outcome: str, code: str | None = "X", node: str = "N", **extra) -> RecoveryEvent:
    return RecoveryEvent(node=node, code=code, level=level, outcome=outcome, **extra)


# Recorridos típicos de un lote
_ABSORBED = [_event(0, "resolved", code=None, attempts=2)]
_ESCALATED_AND_RESOLVED = [
    _event(0, "escalated", "DEDUP_UNAVAILABLE"),
    _event(2, "reported", "DEDUP_UNAVAILABLE"),
    _event(2, "retried", "DEDUP_UNAVAILABLE"),
    _event(2, "resolved", "DEDUP_UNAVAILABLE", duration_s=30.0),
]
_ABORTED = [_event(2, "reported", "PDF_NONE_FOUND"), _event(2, "aborted", "PDF_NONE_FOUND")]
_FATAL = [_event(3, "fatal", "DEDUP_AUTH_REJECTED")]
_QUARANTINED = [
    _event(0, "quarantined", "PDF_SERVICE_UNAVAILABLE", attempts=3),
    _event(0, "quarantined", "PDF_EXTRACTION_FAILED", attempts=1),
]


class TestSummarize:

    def test_empty_batch_has_no_rates(self):
        """Sin errores no hay denominador: las tasas son None, no 0."""
        summary = summarize([])
        assert summary["occurrences"] == 0
        assert summary["hitl_escalation_rate"] is None
        assert summary["transient_absorbed_rate"] is None
        assert summary["mean_recovery_time_s"] is None

    def test_each_error_counts_once(self):
        """Los pasos de un mismo error (escaló, se reportó, se reintentó, se resolvió) son una sola ocurrencia."""
        events = [*_ABSORBED, *_ESCALATED_AND_RESOLVED, *_ABORTED, *_FATAL, *_QUARANTINED]

        summary = summarize(events)

        assert summary["occurrences"] == 6
        assert summary["hitl_escalation_rate"] == round(2 / 6, 4)
        assert summary["human_interventions"] == 2          # retried + aborted
        assert summary["mean_recovery_time_s"] == 30.0
        assert summary["agent_resolutions"] == 0

    def test_transient_absorption_ignores_items_that_were_never_retried(self):
        """Un PDF rechazado en el primer intento no es un transitorio: no entra en la tasa del nivel 0."""
        summary = summarize([*_ABSORBED, *_ESCALATED_AND_RESOLVED, *_QUARANTINED])

        # absorbidos: 1; no absorbidos: el escalado y el PDF que agotó 3 intentos
        assert summary["transient_absorbed_rate"] == round(1 / 3, 4)


class TestCoverage:

    def test_resolution_by_level_per_code(self):
        rows = coverage([*_ABSORBED, *_ESCALATED_AND_RESOLVED, *_ABORTED, *_FATAL])

        assert rows[NO_CODE]["resolved"] == {"0": 1, "1": 0, "2": 0}
        assert rows[NO_CODE]["resolution_rate"]["0"] == 1.0
        dedup = rows["DEDUP_UNAVAILABLE"]
        assert (dedup["occurrences"], dedup["resolved"]["2"], dedup["resolution_rate"]["2"]) == (1, 1, 1.0)
        assert dedup["outcomes"] == {"escalated": 1, "retried": 1}
        assert rows["PDF_NONE_FOUND"]["outcomes"] == {"aborted": 1}
        assert rows["DEDUP_AUTH_REJECTED"]["outcomes"] == {"fatal": 1}


class TestReducer:

    def test_merge_skips_events_already_in_the_state(self):
        """Un subgrafo devuelve sus eventos más los que recibió: no se duplican."""
        a, b = _event(0, "resolved"), _event(2, "reported")

        merged = merge_recovery_events([a], [a, b])

        assert [event.id for event in merged] == [a.id, b.id]

    def test_with_events_appends_to_the_update(self):
        a, b = _event(0, "resolved"), _event(0, "quarantined")
        assert with_events({"recovery_events": [a], "x": 1}, [b]) == {"recovery_events": [a, b], "x": 1}
        assert with_events({"x": 1}, []) == {"x": 1}


class TestFinalizePipeline:

    def test_open_errors_are_closed_as_unresolved_events(self, tmp_path):
        """Todos los errores abiertos al cierre quedan como N3 `unresolved`, no solo el que da la finalización."""
        state = {
            "workspace_dir": str(tmp_path),
            "node_errors": {
                "Deduplicate": build_error("DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado"),
                "PDFIngest": build_error("PDF_NONE_FOUND", "PDFIngest", "Vacío", bucket="b", prefix=""),
            },
            "recovery_events": [_event(2, "reported", "DEDUP_DATA_REJECTED", node="Deduplicate")],
        }

        update = finalize_pipeline(state)

        assert [(e.node, e.level, e.outcome) for e in update["recovery_events"]] == [
            ("Deduplicate", 3, "unresolved"), ("PDFIngest", 3, "unresolved"),
        ]
        metrics = json.loads((tmp_path / "error_metrics.json").read_text(encoding="utf-8"))
        assert metrics["pipeline_status"] == "failed"
        assert metrics["termination"]["code"] == "DEDUP_DATA_REJECTED"
        assert len(metrics["events"]) == 3
        assert metrics["summary"]["coverage"]["DEDUP_DATA_REJECTED"]["outcomes"] == {"unresolved": 1}

    def test_empty_batch_writes_completed_metrics(self, tmp_path):
        state = {
            "workspace_dir": str(tmp_path),
            "termination": build_termination("empty_batch", "EMPTY_BATCH", "Ingest", "ErrorReview[PDFIngest]", "Vacío"),
            "recovery_events": _ABORTED[:1],
        }

        update = finalize_pipeline(state)

        assert update["pipeline_status"] == "completed" and "recovery_events" not in update
        metrics = json.loads((tmp_path / "error_metrics.json").read_text(encoding="utf-8"))
        assert (metrics["pipeline_status"], metrics["termination"]["kind"]) == ("completed", "empty_batch")

    def test_without_workspace_nothing_is_written(self, tmp_path, monkeypatch):
        """Un lote que terminó antes de crear su workspace no escribe en el directorio actual."""
        monkeypatch.chdir(tmp_path)
        assert finalize_pipeline({})["pipeline_status"] == "completed"
        assert list(tmp_path.iterdir()) == []


class TestReportScript:

    @staticmethod
    def _write_run(runs_dir, name: str, events: list[RecoveryEvent], status: str = "completed") -> None:
        folder = runs_dir / name
        folder.mkdir(parents=True)
        payload = {
            "pipeline_status": status,
            "summary": summarize(events),
            "events": [event.model_dump(mode="json") for event in events],
        }
        (folder / "error_metrics.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_aggregates_events_across_runs(self, tmp_path, capsys):
        runs = tmp_path / "runs"
        self._write_run(runs, "lote_a", _ABSORBED + _FATAL, status="failed")
        self._write_run(runs, "lote_b", _ESCALATED_AND_RESOLVED)
        (runs / "lote_sin_metricas").mkdir()
        out_csv = tmp_path / "cobertura.csv"

        assert error_metrics_report.main(["--runs-dir", str(runs), "--csv", str(out_csv)]) == 0

        printed = capsys.readouterr().out
        assert "lote_a" in printed and "lote_b" in printed and "lote_sin_metricas" not in printed
        rows = {row["code"]: row for row in csv.DictReader(out_csv.open(encoding="utf-8"))}
        assert set(rows) == {NO_CODE, "DEDUP_AUTH_REJECTED", "DEDUP_UNAVAILABLE"}
        assert (rows["DEDUP_UNAVAILABLE"]["occurrences"], rows["DEDUP_UNAVAILABLE"]["resolved_l2"]) == ("1", "1")
        assert rows["DEDUP_AUTH_REJECTED"]["fatal"] == "1"

    def test_events_round_trip_through_json(self, tmp_path):
        """Lo que escribe FinalizePipeline se vuelve a leer como `RecoveryEvent` sin perder datos."""
        event = _event(2, "resolved", error_at=datetime.now(timezone.utc) - timedelta(seconds=5), duration_s=5.0)
        self._write_run(tmp_path, "lote", [event])

        ((_, _, events),) = error_metrics_report.load_runs(tmp_path)

        assert events == [event]

    def test_no_runs_is_an_error_exit(self, tmp_path, capsys):
        assert error_metrics_report.main(["--runs-dir", str(tmp_path)]) == 1
        assert "No hay archivos" in capsys.readouterr().out
