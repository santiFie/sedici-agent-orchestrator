"""
Tests unitarios del corte del pipeline ante un error en un subgrafo (hallazgo H1).

H1: el END de un subgrafo no es el END del pipeline. Antes de los gates, si
CrosswalkDedupSubgraph terminaba con un error, el grafo padre seguía hacia
ExportSubgraph con artefactos incompletos o inexistentes.

Estos tests usan subgrafos y nodos sustitutos (stubs): no requieren Docker ni LLM.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

import core.graph as graph_module
import core.subgraphs.crosswalk_dedup as crosswalk_dedup_module
from core.clients.deduplicator_client import DeduplicatorApiError
from core.errors.contract import ErrorCategory
from core.errors.report import build_error
from core.nodes.termination_node import build_termination
from core.state import State


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _stub_phase(name: str, calls: list[str], update: dict | None = None, raises: Exception | None = None):
    """Devuelve un builder async de un subgrafo de un solo nodo que registra su ejecución."""
    async def build():
        def node(state: State) -> dict:
            calls.append(name)
            if raises is not None:
                raise raises
            return update or {}

        graph = StateGraph(State)
        graph.add_node(f"{name}Stub", node)
        graph.add_edge(START, f"{name}Stub")
        graph.add_edge(f"{name}Stub", END)
        return graph.compile(name=f"{name}Subgraph")

    return build


def _stub_node(name: str, calls: list[str], update: dict | None = None):
    """
    Devuelve un nodo que registra su ejecución y devuelve `update`.

    Es async: algunos nodos reemplazados tienen `TimeoutPolicy`, que LangGraph solo acepta async.
    """
    async def node(state: dict) -> dict:
        calls.append(name)
        return update or {}

    return node


@pytest.fixture
def build_pipeline(monkeypatch):
    """
    Arma el grafo padre real (`create_graph`) con las tres fases reemplazadas por stubs.

    Devuelve una función async que recibe las actualizaciones de cada fase,
    ejecuta el pipeline y retorna `(estado_final, fases_ejecutadas)`.
    """
    async def _run(ingest=None, crosswalk=None, export=None):
        calls: list[str] = []
        real_finalize = graph_module.finalize_pipeline

        def finalize_spy(state: dict) -> dict:
            calls.append("Finalize")
            return real_finalize(state)

        monkeypatch.setattr(graph_module, "setup_workspace", lambda state: {})
        monkeypatch.setattr(graph_module, "finalize_pipeline", finalize_spy)
        monkeypatch.setattr(graph_module, "build_ingest_subgraph", _stub_phase("Ingest", calls, ingest))
        monkeypatch.setattr(graph_module, "build_crosswalk_dedup_subgraph", _stub_phase("CrosswalkDedup", calls, crosswalk))
        monkeypatch.setattr(graph_module, "build_export_subgraph", _stub_phase("Export", calls, export))

        pipeline = await graph_module.create_graph(persistence_saver=None)
        final_state = await pipeline.ainvoke({"source_name": "test_source", "node_errors": {}})
        return final_state, calls

    return _run


# ---------------------------------------------------------------------------
# TH1.1 — Corte dentro de CrosswalkDedupSubgraph
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_crosswalk_dedup_stops_after_unresolved_dedup_error(monkeypatch, tmp_path):
    """
    TH1.1 — Si Deduplicate falla y la recuperación no lo resuelve, el subgrafo
    termina sin ejecutar MetadataReconciliation, sin escribir el CSV de dedup
    y devolviendo el error en node_errors para que lo vea el gate del padre.
    """
    calls: list[str] = []
    for attr, name in [
        ("generate_source_crosswalk_config", "GenerateSourceCrosswalkConfig"),
        ("map_source_to_generic",            "MapSourceToGeneric"),
        ("map_sedici_to_generic",            "MapSediciToGeneric"),
        ("pre_dedup_sanitizer",              "PreDedupSanitizer"),
        ("metadata_reconciliation",          "MetadataReconciliation"),
    ]:
        monkeypatch.setattr(crosswalk_dedup_module, attr, _stub_node(name, calls))

    # La recuperación consume su único reintento sin resolver el error
    def failed_recovery(state: dict) -> dict:
        calls.append("DedupRecoveryNode")
        return {"recovery_attempts": {"Deduplicate": 1}}

    monkeypatch.setattr(crosswalk_dedup_module, "dedup_recovery_node", failed_recovery)

    # El operador no resuelve el error: la revisión termina el subgrafo sin tocar el estado
    class UnresolvedReview:
        def __init__(self, node, **_):
            self.node_name = f"ErrorReview[{node}]"

        def destinations(self):
            return (END,)

        def __call__(self, state: dict) -> Command:
            calls.append(self.node_name)
            return Command(goto=END)

    monkeypatch.setattr("core.errors.wiring.ErrorReview", UnresolvedReview)

    # Deduplicate real (con su error_handler), con el servicio rechazando los datos
    client = AsyncMock()
    client.detect_duplicates.side_effect = DeduplicatorApiError("deduplicador no disponible")
    monkeypatch.setattr("core.nodes.dedup_node.DeduplicatorClient", lambda: client)

    dedup_output = tmp_path / "dedup.csv"
    subgraph = await crosswalk_dedup_module.build_crosswalk_dedup_subgraph()
    result = await subgraph.ainvoke({
        "input_source_type": "csv",
        "source_name": "test_source",
        "enrichment_enabled": False,
        "generic_sedici_csv_path": str(tmp_path / "generic_sedici.csv"),
        "generic_source_csv_path": str(tmp_path / "generic_source.csv"),
        "dedup_output_csv_path": str(dedup_output),
        "node_errors": {},
    })

    assert calls == [
        "GenerateSourceCrosswalkConfig", "MapSourceToGeneric", "MapSediciToGeneric",
        "PreDedupSanitizer", "DedupRecoveryNode", "ErrorReview[Deduplicate]",
    ]
    assert client.detect_duplicates.call_count == 1
    assert "deduplicador no disponible" in result["node_errors"]["Deduplicate"].message
    assert not dedup_output.exists()


# ---------------------------------------------------------------------------
# TH1.2 — Corte en el grafo padre
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pipeline_runs_all_phases_when_no_errors(build_pipeline):
    """TH1.2 (control) — Sin errores corren las tres fases y el pipeline cierra en "completed"."""
    final_state, calls = await build_pipeline()

    assert calls == ["Ingest", "CrosswalkDedup", "Export", "Finalize"]
    assert final_state["pipeline_status"] == "completed"
    assert "termination" not in final_state


@pytest.mark.asyncio
async def test_unresolved_crosswalk_dedup_error_does_not_reach_export(build_pipeline):
    """
    TH1.2 (regresión de H1) — Si CrosswalkDedup termina con node_errors["Deduplicate"],
    el gate corta a FinalizePipeline: ExportSubgraph no se ejecuta y el cierre
    lo convierte en un fatal `unresolved` que conserva el code del error (D4 de H4).
    """
    error = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "Job de deduplicación FAILED")
    final_state, calls = await build_pipeline(crosswalk={"node_errors": {"Deduplicate": error}})

    assert calls == ["Ingest", "CrosswalkDedup", "Finalize"]
    assert final_state["pipeline_status"] == "failed"
    termination = final_state["termination"]
    assert {key: termination[key] for key in ("kind", "code", "phase", "node", "message")} == {
        "kind": "fatal",
        "code": "DEDUP_DATA_REJECTED",
        "phase": "CrosswalkDedup",
        "node": "Deduplicate",
        "message": "Job de deduplicación FAILED",
    }
    assert termination["cause"].category is ErrorCategory.UNRESOLVED


@pytest.mark.asyncio
async def test_ingest_termination_skips_remaining_phases(build_pipeline):
    """TH1.2 — Una finalización al terminar Ingest corta antes de CrosswalkDedup y se conserva tal cual."""
    termination = build_termination("fatal", "SERVICE_UNAVAILABLE", "Ingest", "PDFIngest", "MinIO no respondió")

    final_state, calls = await build_pipeline(ingest={"termination": termination})

    assert calls == ["Ingest", "Finalize"]
    assert final_state["pipeline_status"] == "failed"
    assert final_state["termination"] == termination


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected_status"),
    [("fatal", "failed"), ("human_abort", "failed"), ("empty_batch", "completed")],
)
async def test_crosswalk_dedup_termination_skips_export(build_pipeline, kind, expected_status):
    """
    TH1.2 — Cualquiera de las tres finalizaciones al terminar CrosswalkDedup corta
    antes de Export; solo "empty_batch" cierra en "completed", porque no es un error.
    """
    termination = build_termination(kind, "TEST_CODE", "CrosswalkDedup", "Deduplicate", "finalización de prueba")

    final_state, calls = await build_pipeline(crosswalk={"termination": termination})

    assert calls == ["Ingest", "CrosswalkDedup", "Finalize"]
    assert final_state["pipeline_status"] == expected_status


@pytest.mark.asyncio
async def test_export_error_is_reflected_in_final_status(build_pipeline):
    """TH1.2 — Export es la última fase: no hay nada que cortar, pero su error debe dejar el cierre en "failed"."""
    error = build_error("DSPACE_AUTH_REJECTED", "DryRunImport", "401", collection="c")
    final_state, calls = await build_pipeline(export={"node_errors": {"DryRunImport": error}})

    assert calls == ["Ingest", "CrosswalkDedup", "Export", "Finalize"]
    assert final_state["pipeline_status"] == "failed"
    assert final_state["termination"]["phase"] == "Export"


# ---------------------------------------------------------------------------
# TH1.4 — Los errores inesperados (Nivel 3) siguen rompiendo el grafo
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unexpected_exception_propagates_without_finalize(monkeypatch):
    """
    TH1.4 — Una excepción inesperada dentro de CrosswalkDedup no la absorbe ningún gate:
    ainvoke la propaga con su tipo original y no corren ni Export ni FinalizePipeline.
    """
    calls: list[str] = []
    monkeypatch.setattr(graph_module, "setup_workspace", lambda state: {})
    monkeypatch.setattr(graph_module, "finalize_pipeline", _stub_node("Finalize", calls))
    monkeypatch.setattr(graph_module, "build_ingest_subgraph", _stub_phase("Ingest", calls))
    monkeypatch.setattr(
        graph_module, "build_crosswalk_dedup_subgraph",
        _stub_phase("CrosswalkDedup", calls, raises=KeyError("campo_inexistente")),
    )
    monkeypatch.setattr(graph_module, "build_export_subgraph", _stub_phase("Export", calls))

    pipeline = await graph_module.create_graph(persistence_saver=None)
    with pytest.raises(KeyError, match="campo_inexistente"):
        await pipeline.ainvoke({"source_name": "test_source", "node_errors": {}})

    assert calls == ["Ingest", "CrosswalkDedup"]
