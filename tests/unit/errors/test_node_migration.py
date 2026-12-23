"""
Tests unitarios de la fase F3 de H4: nodos que reportan con el `ErrorContract`.

Cubren lo que antes se perdía o cortaba mal:
  - la segunda validación del crosswalk, cuyo resultado se ignoraba;
  - nodos que seguían corriendo después de una finalización (lote vacío del
    sanitizer, PDFs que fallaron todos, SAF que no se pudo generar);
  - el modo paso a paso, que combina `node_errors` como el reducer (D23).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import packages.bulk_import.graph as graph_module
import packages.bulk_import.subgraphs.crosswalk_dedup as crosswalk_dedup_module
import packages.bulk_import.subgraphs.export as export_module
import packages.bulk_import.subgraphs.ingest as ingest_module
from packages.bulk_import.nodes.crosswalk_base.base import BaseCrosswalkGenerator, CrosswalkConfigInvalidError
from packages.bulk_import.nodes.source_to_generic.node import _finalize_or_report
from packages.bulk_import.nodes.termination_node import build_termination
from packages.bulk_import.errors.contract import ErrorCategory
from packages.bulk_import.errors.report import build_error, clear_error, report


# ---------------------------------------------------------------------------
# Validación del config de crosswalk
# ---------------------------------------------------------------------------

class _Generator(BaseCrosswalkGenerator):
    """Generador mínimo: cada hook se reemplaza por un MagicMock en el test."""

    def prepare_context(self, state):  # pragma: no cover - no se usa
        return {}

    def build_prompt(self, context, remaining_columns, feedback=None):  # pragma: no cover
        return ""

    async def resolve_separator_settings(self, mappings, context):  # pragma: no cover
        return {}

    def build_result(self, config_path, context):
        return {"config": config_path}


def _generator(validations: list[Any]) -> _Generator:
    generator = _Generator()
    generator.save_config_file = MagicMock(return_value="/cfg.json")
    generator.post_validate = AsyncMock(side_effect=validations)
    generator.execute_llm_mapping = AsyncMock(return_value=[])
    generator.validate_mappings = MagicMock(return_value=[])
    return generator


_DRAFT = {"det_mappings": [], "mappings": [], "remaining_cols": ["col"], "settings": {}}
_FAILED = {"ok": False, "retry_feedback": "faltan columnas", "missing": ["dc.title"]}


class TestCrosswalkValidation:

    @pytest.mark.asyncio
    async def test_second_validation_failure_is_no_longer_ignored(self):
        """Antes de H4, `finalize_config` no leía la validación del reintento."""
        generator = _generator([_FAILED, _FAILED])
        with pytest.raises(CrosswalkConfigInvalidError) as info:
            await generator.finalize_config(_DRAFT, {"output_config_path": "/cfg.json"})
        assert (info.value.missing_columns, info.value.attempts) == (["dc.title"], 2)
        assert generator.execute_llm_mapping.call_count == 1

    @pytest.mark.asyncio
    async def test_retry_that_fixes_the_config_passes(self):
        generator = _generator([_FAILED, {"ok": True}])
        assert await generator.finalize_config(_DRAFT, {"output_config_path": "/cfg.json"}) == {"config": "/cfg.json"}

    @pytest.mark.asyncio
    async def test_separator_only_failure_is_tolerated(self):
        """Una validación que falla solo por separadores (sin `retry_feedback`) se acepta, como antes."""
        generator = _generator([{"ok": False}])
        assert await generator.finalize_config(_DRAFT, {"output_config_path": "/cfg.json"}) == {"config": "/cfg.json"}

    @pytest.mark.asyncio
    async def test_node_reports_crosswalk_config_invalid(self):
        generator = MagicMock()
        generator.finalize_config = AsyncMock(side_effect=CrosswalkConfigInvalidError("/cfg.json", ["dc.title"], 2))

        update = await _finalize_or_report(generator, _DRAFT, {}, "GenerateSourceCrosswalkConfig")

        # H6: queda abierto, para que el operador pueda regenerar el config desde ErrorReview
        error = update["node_errors"]["GenerateSourceCrosswalkConfig"]
        assert (error.code, error.category) == ("CROSSWALK_CONFIG_INVALID", ErrorCategory.HUMAN_RECOVERABLE)
        assert error.context == {"config_path": "/cfg.json", "missing_columns": ["dc.title"], "attempts": 2}


# ---------------------------------------------------------------------------
# Una finalización corta el subgrafo
# ---------------------------------------------------------------------------

def _recorder(name: str, calls: list[str], update: dict | None = None):
    # Async: algunos nodos reemplazados tienen `TimeoutPolicy`, que LangGraph solo acepta async
    async def node(state: dict) -> dict:
        calls.append(name)
        return update or {}

    return node


@pytest.mark.asyncio
async def test_pdf_ingest_fatal_skips_curation(monkeypatch):
    calls: list[str] = []
    fatal = report(build_error("MINIO_BUCKET_NOT_FOUND", "PDFIngest", "no existe", bucket="b"))
    monkeypatch.setattr(ingest_module, "pdf_ingest_node", _recorder("PDFIngest", calls, fatal))
    monkeypatch.setattr(ingest_module, "curate_metadata_node", _recorder("CurateMetadata", calls))
    monkeypatch.setattr(ingest_module, "validate_input_csvs_node", _recorder("ValidateInputCSVs", calls))

    subgraph = await ingest_module.build_ingest_subgraph()
    result = await subgraph.ainvoke({"input_source_type": "pdf_minio"})

    assert calls == ["PDFIngest"]
    assert result["termination"]["code"] == "MINIO_BUCKET_NOT_FOUND"


@pytest.mark.asyncio
async def test_empty_batch_does_not_reach_deduplicate(monkeypatch):
    """Efecto 6 de §1: Deduplicate ya no corre después de que el sanitizer vació el lote."""
    calls: list[str] = []
    empty = {"termination": build_termination("empty_batch", "EMPTY_BATCH", "CrosswalkDedup", "PreDedupSanitizer", "vacío")}
    for attr, name, update in [
        ("generate_source_crosswalk_config", "GenerateSourceCrosswalkConfig", None),
        ("map_source_to_generic", "MapSourceToGeneric", None),
        ("map_sedici_to_generic", "MapSediciToGeneric", None),
        ("pre_dedup_sanitizer", "PreDedupSanitizer", empty),
        ("deduplicate", "Deduplicate", None),
    ]:
        monkeypatch.setattr(crosswalk_dedup_module, attr, _recorder(name, calls, update))

    subgraph = await crosswalk_dedup_module.build_crosswalk_dedup_subgraph()
    result = await subgraph.ainvoke({"input_source_type": "csv", "enrichment_enabled": False})

    assert calls == ["GenerateSourceCrosswalkConfig", "MapSourceToGeneric", "MapSediciToGeneric", "PreDedupSanitizer"]
    assert result["termination"]["kind"] == "empty_batch"


@pytest.mark.asyncio
async def test_invalid_crosswalk_config_does_not_reach_mapping(monkeypatch):
    calls: list[str] = []
    invalid = report(build_error(
        "CROSSWALK_CONFIG_INVALID", "GenerateSourceCrosswalkConfig", "inválido", config_path="/cfg.json",
    ))
    monkeypatch.setattr(
        crosswalk_dedup_module, "generate_source_crosswalk_config",
        _recorder("GenerateSourceCrosswalkConfig", calls, invalid),
    )
    monkeypatch.setattr(crosswalk_dedup_module, "map_source_to_generic", _recorder("MapSourceToGeneric", calls))

    subgraph = await crosswalk_dedup_module.build_crosswalk_dedup_subgraph()
    await subgraph.ainvoke({"input_source_type": "csv"})

    assert calls == ["GenerateSourceCrosswalkConfig"]


@pytest.mark.asyncio
async def test_saf_failure_does_not_touch_dspace(monkeypatch):
    calls: list[str] = []
    failed = report(build_error("SAF_GENERATION_FAILED", "GenerateSafToImport", "x", csv_path="a", saf_path="b"))
    for attr, name, update in [
        ("generate_sedici_target_crosswalk_config", "GenerateSediciTargetConfig", None),
        ("map_to_sedici_format", "MapToSediciFormat", None),
        ("metadata_corrections", "MetadataCorrections", None),
        ("generate_saf_to_import", "GenerateSafToImport", failed),
        ("validate_dspace_target", "ValidateDspaceTarget", None),
    ]:
        monkeypatch.setattr(export_module, attr, _recorder(name, calls, update))

    subgraph = await export_module.build_export_subgraph()
    result = await subgraph.ainvoke({})

    assert calls[-1] == "GenerateSafToImport"
    assert result["termination"]["code"] == "SAF_GENERATION_FAILED"


# ---------------------------------------------------------------------------
# Modo paso a paso (D23)
# ---------------------------------------------------------------------------

class TestStepMode:

    def _run(self, monkeypatch, functions: dict[str, Any], stop_after: str, state: dict) -> dict:
        steps = [(name, name) for name in functions]
        monkeypatch.setattr(graph_module, "PIPELINE_STEPS", steps)
        monkeypatch.setattr(graph_module, "_NODE_FUNCTIONS", functions)
        return graph_module.run_pipeline_until_step(state, stop_after)

    def test_async_nodes_are_awaited(self, monkeypatch):
        """Un nodo async devuelve una corrutina: el paso a paso espera su resultado en lugar de descartarlo."""
        async def mapping(state: dict) -> dict:
            return {"generic_source_csv_path": "/gen.csv"}

        state: dict = {}
        results = self._run(monkeypatch, {"MapSourceToGeneric": mapping}, "MapSourceToGeneric", state)

        assert results["MapSourceToGeneric"] == {"generic_source_csv_path": "/gen.csv"}
        assert state["generic_source_csv_path"] == "/gen.csv"

    def test_clear_error_does_not_drop_other_errors(self, monkeypatch):
        """El paso a paso combina node_errors por clave, como el reducer del grafo compilado."""
        other = build_error("DSPACE_AUTH_REJECTED", "DryRunImport", "x", collection="c")
        state = {"node_errors": {"DryRunImport": other}}

        self._run(monkeypatch, {"Deduplicate": lambda s: clear_error("Deduplicate")}, "Deduplicate", state)

        assert state["node_errors"] == {"DryRunImport": other}

    def test_second_pending_separator_is_finalized(self, monkeypatch):
        """Sin HITL, un borrador que vuelve a quedar pendiente se cierra con el separador propuesto."""
        drafts = []

        async def finalize(state: dict) -> dict:
            drafts.append(state["source_crosswalk_draft"])
            if len(drafts) == 1:
                return {"source_crosswalk_draft": {"attempts": 1}}
            return {"source_crosswalk_draft": None, "source_crosswalk_config": "/cfg.json"}

        state: dict = {"source_crosswalk_draft": {"attempts": 0}}
        self._run(monkeypatch, {"FinalizeSourceCrosswalkConfig": finalize}, "FinalizeSourceCrosswalkConfig", state)

        assert drafts == [{"attempts": 0}, {"attempts": 1}]
        assert state["source_crosswalk_config"] == "/cfg.json"

    def test_stops_on_open_error(self, monkeypatch):
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "rechazado")
        results = self._run(
            monkeypatch,
            {"Deduplicate": lambda s: report(err), "MetadataReconciliation": lambda s: {"x": 1}},
            "MetadataReconciliation",
            {},
        )
        assert list(results) == ["Deduplicate"]
        assert results["Deduplicate"]["__error__"] is err

    def test_stops_on_termination(self, monkeypatch):
        fatal = report(build_error("DRY_RUN_FAILED", "DryRunImport", "FAILED", collection="c"))
        results = self._run(
            monkeypatch,
            {"DryRunImport": lambda s: fatal, "ImportToDspace": lambda s: {"x": 1}},
            "ImportToDspace",
            {},
        )
        assert list(results) == ["DryRunImport"]
