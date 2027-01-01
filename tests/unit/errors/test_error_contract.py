"""
Tests unitarios del núcleo del contrato de error (H4, fase F1).

Verifican, sin grafo de pipeline ni servicios:
  - el catálogo central (D3, D29) y las intenciones de sus opciones (D21, D30);
  - `build_error`, `add_context` y `escalate` (D10, D25);
  - `report`, `clear_error` y el reducer `merge_node_errors` (D4, D6);
  - que un `ErrorContract` sobrevive al checkpointer de LangGraph;
  - los atributos estructurados de las excepciones de los clientes (D25).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Optional, TypedDict
from unittest.mock import MagicMock, patch

import pytest
import httpx
import requests
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import ResourceNotFound, ServiceError, ServiceFailed
from packages.bulk_import.errors.catalog import ERROR_CODES, ErrorCodeSpec, get_spec
from packages.bulk_import.errors.context import MAX_DETAIL_CHARS, sanitize_detail
from packages.bulk_import.errors.contract import CATEGORY_LEVEL, ErrorCategory, ErrorContract
from packages.bulk_import.errors.intent import RETRY, Intent, IntentKind, resume_at
from packages.bulk_import.errors.report import (
    add_context,
    build_error,
    clear_error,
    close_unresolved,
    escalate,
    merge_node_errors,
    report,
)
from packages.bulk_import.nodes.termination_node import PHASE_OF


# ---------------------------------------------------------------------------
# Catálogo
# ---------------------------------------------------------------------------

class TestCatalog:

    def test_unknown_code_raises(self):
        with pytest.raises(ValueError, match="desconocido"):
            get_spec("NO_EXISTE")

    def test_catalog_is_read_only(self):
        with pytest.raises(TypeError):
            ERROR_CODES["NUEVO"] = ERROR_CODES["DRY_RUN_FAILED"]  # type: ignore[index]

    @pytest.mark.parametrize("code", sorted(ERROR_CODES))
    def test_every_spec_has_description_and_valid_category(self, code: str):
        spec = ERROR_CODES[code]
        assert isinstance(spec, ErrorCodeSpec)
        assert spec.description
        # unresolved solo lo asigna el gate: ningún code entra con esa categoría (D2)
        assert spec.category is not ErrorCategory.UNRESOLVED

    @pytest.mark.parametrize(
        "code", sorted(c for c, s in ERROR_CODES.items() if s.category is ErrorCategory.TRANSIENT)
    )
    def test_transient_codes_offer_retry_later(self, code: str):
        """
        D30: un transitorio agotado pasa al humano con "reintentar más tarde". DSpace revalida
        primero el destino (D21).
        """
        review = ERROR_CODES[code].review
        assert review is not None
        expected = resume_at("dspace_target") if code == "DSPACE_UNAVAILABLE" else RETRY
        assert review.options["retry_later"] == expected

    @pytest.mark.parametrize(
        "code", sorted(c for c, s in ERROR_CODES.items() if s.review is not None)
    )
    def test_every_review_can_terminate(self, code: str):
        """El operador siempre puede cancelar la importación del lote."""
        intents = ERROR_CODES[code].review.options.values()
        assert any(intent.kind is IntentKind.TERMINATE for intent in intents)

    def test_fatal_codes_have_no_review(self):
        """Un fatal va directo a termination: nunca llega a un ErrorReview (D4)."""
        for code, spec in ERROR_CODES.items():
            if spec.category is ErrorCategory.FATAL:
                assert spec.review is None, code

    def test_dspace_target_options_resume_at_validation(self):
        """D21: corregir el destino revalida desde ValidateDspaceTarget, falle quien falle."""
        for code in ("DSPACE_UNAVAILABLE", "DSPACE_COLLECTION_NOT_FOUND", "DSPACE_COLLECTION_INVALID"):
            options = ERROR_CODES[code].review.options
            assert all(
                intent == resume_at("dspace_target")
                for option_id, intent in options.items() if option_id != "abort"
            )

    @pytest.mark.parametrize("code", sorted(c for c in ERROR_CODES if c.endswith("_AUTH_REJECTED")))
    def test_rejected_credentials_are_fatal(self, code: str):
        """D7 de H6: el operador no puede corregir credenciales desde una revisión, en ningún servicio."""
        assert ERROR_CODES[code].category is ErrorCategory.FATAL

    @pytest.mark.parametrize("code", ["LLM_UNAVAILABLE", "LLM_OUTPUT_INVALID"])
    def test_llm_failures_are_fatal(self, code: str):
        """D15 de H6: el fallback entre proveedores ya reintentó."""
        assert ERROR_CODES[code].category is ErrorCategory.FATAL

    def test_invalid_crosswalk_config_restarts_from_generate(self):
        options = ERROR_CODES["CROSSWALK_CONFIG_INVALID"].review.options
        assert options["retry"] == resume_at("source_config")


class TestIntent:

    def test_resume_at_requires_point(self):
        with pytest.raises(ValidationError):
            Intent(kind=IntentKind.RESUME_AT)

    def test_other_intents_reject_point(self):
        with pytest.raises(ValidationError):
            Intent(kind=IntentKind.RETRY, point="x")


# ---------------------------------------------------------------------------
# build_error y context
# ---------------------------------------------------------------------------

class TestBuildError:

    def test_category_comes_from_catalog(self):
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado", detail="columna dc.title vacía")
        assert err.category is ErrorCategory.HUMAN_RECOVERABLE
        assert err.node == "Deduplicate"
        assert err.context == {"detail": "columna dc.title vacía"}
        assert err.escalations == ()

    def test_context_extra_fields_are_rejected(self):
        with pytest.raises(ValidationError):
            build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "x", collection="c", foo=1)

    def test_context_required_fields_are_enforced(self):
        with pytest.raises(ValidationError):
            build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "x")

    def test_context_keeps_only_set_fields(self):
        err = build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "x", job_id=7)
        assert err.context == {"job_id": 7}

    def test_detail_is_truncated(self):
        err = build_error("DRY_RUN_FAILED", "DryRunImport", "x", collection="c", detail="a" * 5000)
        assert len(err.context["detail"]) <= MAX_DETAIL_CHARS + 5

    def test_pdf_sample_is_limited(self):
        sample = [{"object": f"f{i}.pdf", "error": "corrupto"} for i in range(6)]
        with pytest.raises(ValidationError):
            build_error("PDF_ALL_FAILED", "PDFIngest", "x", bucket="b", total=6, failed=6, sample=sample)

    def test_contract_is_immutable(self):
        err = build_error("DRY_RUN_FAILED", "DryRunImport", "x", collection="c")
        with pytest.raises(ValidationError):
            err.code = "OTRO"  # type: ignore[misc]


class TestSanitizeDetail:

    def test_removes_bearer_token(self):
        assert "abc.def" not in sanitize_detail("Authorization: Bearer abc.def")

    def test_removes_json_secrets(self):
        text = sanitize_detail('{"access": "tok123", "refresh": "r", "detail": "ok"}')
        assert "tok123" not in text and '"detail": "ok"' in text

    def test_removes_emails(self):
        assert "admin@sedici.unlp.edu.ar" not in sanitize_detail("usuario admin@sedici.unlp.edu.ar rechazado")


# ---------------------------------------------------------------------------
# add_context y escalate
# ---------------------------------------------------------------------------

class TestEscalation:

    def _dedup_error(self) -> ErrorContract:
        return build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "No responde", detail="d")

    def test_add_context_appends(self):
        err = add_context(self._dedup_error(), row=3)
        assert err.context == {"detail": "d", "row": 3}

    def test_add_context_cannot_overwrite(self):
        with pytest.raises(ValueError, match="sobrescribir"):
            add_context(self._dedup_error(), detail="otro")

    def test_add_context_is_validated(self):
        with pytest.raises(ValidationError):
            add_context(self._dedup_error(), campo_inexistente=1)

    def test_escalate_records_step_and_context(self):
        err = escalate(
            self._dedup_error(), ErrorCategory.HUMAN_RECOVERABLE,
            by="error_handler", reason="retries_exhausted", http_status=503,
        )
        assert err.category is ErrorCategory.HUMAN_RECOVERABLE
        assert err.code == "DEDUP_SERVICE_UNAVAILABLE"  # el code se conserva
        assert err.context["http_status"] == 503
        (step,) = err.escalations
        assert (step.from_category, step.to_category, step.by, step.reason) == (
            ErrorCategory.TRANSIENT, ErrorCategory.HUMAN_RECOVERABLE, "error_handler", "retries_exhausted",
        )

    def test_escalate_is_monotonic(self):
        err = escalate(self._dedup_error(), ErrorCategory.HUMAN_RECOVERABLE, by="x", reason="r")
        with pytest.raises(ValueError, match="inválido"):
            escalate(err, ErrorCategory.AGENT_RECOVERABLE, by="x", reason="r")
        with pytest.raises(ValueError):
            escalate(err, ErrorCategory.HUMAN_RECOVERABLE, by="x", reason="r")

    def test_transient_exhausted_goes_to_human(self):
        """D30: el error_handler sube un transitorio agotado a human_recoverable."""
        err = build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "Sin conexión")
        err = escalate(err, ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted")
        assert err.category is ErrorCategory.HUMAN_RECOVERABLE
        assert err.escalations[0].from_category is ErrorCategory.TRANSIENT

    def test_category_levels_cover_all_categories(self):
        assert set(CATEGORY_LEVEL) == set(ErrorCategory)


# ---------------------------------------------------------------------------
# report, clear_error y reducer
# ---------------------------------------------------------------------------

class TestReport:

    def test_open_error_goes_to_node_errors(self):
        err = build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "404", collection="c", http_status=404)
        update = report(err)
        assert update["node_errors"] == {"ValidateDspaceTarget": err}
        (event,) = update["recovery_events"]
        assert (event.node, event.code, event.level, event.outcome) == (
            "ValidateDspaceTarget", "DSPACE_COLLECTION_NOT_FOUND", 2, "reported",
        )

    def test_fatal_error_goes_to_termination_with_cause(self):
        err = build_error("DRY_RUN_FAILED", "DryRunImport", "FAILED", collection="c", process_id="3")
        update = report(err)
        assert set(update) == {"termination", "recovery_events"}
        (event,) = update["recovery_events"]
        assert (event.level, event.outcome, event.code) == (3, "fatal", "DRY_RUN_FAILED")
        termination = update["termination"]
        assert termination["kind"] == "fatal"
        assert termination["code"] == "DRY_RUN_FAILED"
        assert termination["phase"] == PHASE_OF["DryRunImport"]
        assert termination["node"] == "DryRunImport"
        assert termination["cause"] is err

    def test_close_unresolved_keeps_code(self):
        """D4: un error abierto al final de la fase conserva su code."""
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado")
        termination = close_unresolved(err, by="CrosswalkDedupGate")
        assert termination["code"] == "DEDUP_DATA_REJECTED"
        assert termination["cause"].category is ErrorCategory.UNRESOLVED
        assert termination["cause"].escalations[-1].reason == "phase_ended_open"

    def test_clear_error(self):
        assert clear_error("Deduplicate") == {"node_errors": {"Deduplicate": None}}

    def test_merge_node_errors(self):
        a = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "a")
        b = build_error("DSPACE_COLLECTION_NOT_FOUND", "DryRunImport", "b", collection="c")
        merged = merge_node_errors({"Deduplicate": a}, {"DryRunImport": b})
        assert merged == {"Deduplicate": a, "DryRunImport": b}
        assert merge_node_errors(merged, {"Deduplicate": None}) == {"DryRunImport": b}
        assert merge_node_errors(None, {"X": None}) == {}
        assert merge_node_errors({"Deduplicate": a}, None) == {"Deduplicate": a}


class _ReducerState(TypedDict, total=False):
    node_errors: Annotated[dict[str, ErrorContract], merge_node_errors]
    step: int


def test_error_contract_survives_checkpointer():
    """El contrato se guarda en el checkpoint y vuelve como ErrorContract, con el reducer aplicado."""
    err = build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "404", collection="c", http_status=404)
    other = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "x")

    builder = StateGraph(_ReducerState)
    builder.add_node("fail_a", lambda s: report(other))
    builder.add_node("fail_b", lambda s: report(err))
    builder.add_node("resolve_a", lambda s: clear_error("Deduplicate"))
    builder.add_edge(START, "fail_a")
    builder.add_edge("fail_a", "fail_b")
    builder.add_edge("fail_b", "resolve_a")
    builder.add_edge("resolve_a", END)
    graph = builder.compile(checkpointer=InMemorySaver())

    config = {"configurable": {"thread_id": "t"}}
    graph.invoke({"step": 0}, config)
    stored = graph.get_state(config).values["node_errors"]

    assert list(stored) == ["ValidateDspaceTarget"]
    restored: Optional[ErrorContract] = stored["ValidateDspaceTarget"]
    assert isinstance(restored, ErrorContract)
    assert restored == err


# ---------------------------------------------------------------------------
# Excepciones de los clientes (D25)
# ---------------------------------------------------------------------------

class TestClientExceptionAttributes:

    def test_defaults_keep_message(self):
        exc = ServiceFailed("deduplicator", "mensaje")
        assert str(exc) == "mensaje"
        assert (exc.http_status, exc.job_id, exc.detail) == (None, None, None)

    @pytest.mark.asyncio
    async def test_failed_job_carries_job_id_and_observations(self):
        client = DeduplicatorClient("http://localhost:8000", "u", "p", poll_interval=0.01)
        resp = MagicMock(spec=httpx.Response)
        resp.is_success = True
        resp.json.return_value = {"status": "FAILED", "progress": 25.0, "observations": "columna vacía"}

        with patch.object(client._session, "get", return_value=resp):
            with pytest.raises(ServiceFailed) as info:
                await client._wait_for_job(job_id=88)

        assert info.value.job_id == 88
        assert info.value.detail == "columna vacía"
        assert "falló en el servidor" in str(info.value)

    @pytest.mark.asyncio
    async def test_http_error_carries_status(self):
        client = DeduplicatorClient("http://localhost:8000", "u", "p")
        resp = MagicMock(spec=httpx.Response)
        resp.is_success = False
        resp.status_code = 404
        resp.text = "no encontrado"

        with patch.object(client._session, "get", return_value=resp):
            with pytest.raises(ResourceNotFound) as info:
                await client._download_results(job_id=5)

        assert (info.value.http_status, info.value.job_id, info.value.detail) == (404, 5, "no encontrado")

    def test_exception_attributes_fit_context_model(self):
        """Los atributos de la excepción entran directo en el context del code."""
        exc = ServiceError("deduplicator", "x", http_status=500, job_id=3, detail="boom")
        err = build_error(
            "DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", str(exc),
            http_status=exc.http_status, job_id=exc.job_id, detail=exc.detail,
        )
        assert err.context == {"http_status": 500, "job_id": 3, "detail": "boom"}


# ---------------------------------------------------------------------------
# Observabilidad (D17)
# ---------------------------------------------------------------------------

def test_report_tags_the_current_trace(monkeypatch):
    run = MagicMock()
    monkeypatch.setattr("packages.bulk_import.errors.report.get_current_run_tree", lambda: run)
    err = escalate(
        build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "x"),
        ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted",
    )

    report(err)

    run.add_tags.assert_called_once_with(["error:DEDUP_SERVICE_UNAVAILABLE", "error_category:human_recoverable"])
    metadata = run.add_metadata.call_args.args[0]
    assert metadata["error_node"] == "Deduplicate"
    assert metadata["error_escalations"][0]["reason"] == "retries_exhausted"


def test_report_without_trace_is_a_no_op(monkeypatch):
    monkeypatch.setattr("packages.bulk_import.errors.report.get_current_run_tree", lambda: None)
    assert "node_errors" in report(build_error("DEDUP_DATA_REJECTED", "Deduplicate", "x"))


# ---------------------------------------------------------------------------
# Cobertura del catálogo (§6)
# ---------------------------------------------------------------------------

_CORE = Path(__file__).resolve().parents[3] / "packages" / "bulk_import"
# Llamadas que reciben un code como primer argumento literal
_EMITTERS = re.compile(r'(?:build_error|Classification|_fatal|_fail)\(\s*"([A-Z][A-Z_]+)"')
# Codes que el catálogo declara pero ningún nodo emite todavía, con el motivo
_NOT_EMITTED_YET: dict[str, str] = {}


def _emitted_codes() -> set[str]:
    from packages.bulk_import.errors.service_codes import (
        DSPACE_DRY_RUN_CODES,
        DSPACE_TARGET_CODES,
        SERVICE_CODES,
        TRANSFORM_CODES,
    )

    # Los codes de las tablas de servicios también se emiten: los usa `classify_service_error` (spec 018)
    tables = [*SERVICE_CODES.values(), DSPACE_TARGET_CODES, DSPACE_DRY_RUN_CODES, TRANSFORM_CODES]
    codes = {code for table in tables for code in table.values()}
    for path in _CORE.rglob("*.py"):
        codes.update(_EMITTERS.findall(path.read_text(encoding="utf-8")))
    return codes


def test_every_emitted_code_is_in_the_catalog():
    """Un code que el código emite y el catálogo no conoce rompería build_error en tiempo de ejecución."""
    assert _emitted_codes() - set(ERROR_CODES) == set()


def test_every_catalog_code_is_emitted():
    """El catálogo no acumula codes muertos (salvo los anotados con su motivo)."""
    assert set(ERROR_CODES) - _emitted_codes() == set(_NOT_EMITTED_YET)
