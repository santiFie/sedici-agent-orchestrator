"""
Tests unitarios del nodo de cierre FinalizePipeline y sus helpers
(packages/bulk_import/nodes/termination_node.py). Corresponden a TH1.3 del plan de H1.
"""

import pytest

from packages.bulk_import.errors.contract import ErrorCategory
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.nodes.termination_node import (
    PHASE_OF,
    build_termination,
    finalize_pipeline,
    has_unresolved_errors,
)
from packages.bulk_import.subgraphs.crosswalk_dedup import build_crosswalk_dedup_subgraph
from packages.bulk_import.subgraphs.export import build_export_subgraph
from packages.bulk_import.subgraphs.ingest import build_ingest_subgraph


def test_build_termination_rejects_unknown_kind():
    """El contrato solo admite las tres finalizaciones definidas: un tipo desconocido es un bug."""
    with pytest.raises(ValueError, match="Tipo de finalización inválido"):
        build_termination("timeout", "X", "Ingest", "PDFIngest", "mensaje")


_DEDUP_ERROR = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "Job FAILED")


@pytest.mark.parametrize(
    ("node_errors", "expected"),
    [
        (None, False),                           # el estado no tiene node_errors
        ({}, False),                             # el nodo resolvió su error con clear_error
        ({"Deduplicate": _DEDUP_ERROR}, True),   # error abierto
    ],
    ids=["sin_node_errors", "vacio", "error_abierto"],
)
def test_has_unresolved_errors(node_errors, expected):
    """Cuenta como error pendiente cualquier error abierto en node_errors."""
    state = {} if node_errors is None else {"node_errors": node_errors}
    assert has_unresolved_errors(state) is expected


def test_finalize_completes_without_errors():
    """Sin finalización ni errores pendientes, el pipeline cierra en "completed"."""
    assert finalize_pipeline({"node_errors": {}}) == {"pipeline_status": "completed"}


def test_finalize_closes_open_error_as_unresolved():
    """
    Con un error abierto y sin finalización (caso H1), el cierre lo convierte en un
    fatal `unresolved` que conserva el code, el nodo y la fase del error (D4 de H4).
    """
    sanitizer = build_error("SANITIZER_INPUT_UNREADABLE", "PreDedupSanitizer", "ilegible", path="/x.csv")
    updates = finalize_pipeline({"node_errors": {"Deduplicate": _DEDUP_ERROR, "PreDedupSanitizer": sanitizer}})

    assert updates["pipeline_status"] == "failed"
    termination = updates["termination"]
    assert (termination["kind"], termination["code"], termination["phase"], termination["node"]) == (
        "fatal", "DEDUP_DATA_REJECTED", "CrosswalkDedup", "Deduplicate",
    )
    assert termination["message"] == "Job FAILED"
    assert termination["cause"].category is ErrorCategory.UNRESOLVED
    assert termination["cause"].escalations[-1].by == "FinalizePipeline"


@pytest.mark.parametrize(
    ("kind", "expected_status"),
    [("fatal", "failed"), ("human_abort", "failed"), ("empty_batch", "completed")],
)
def test_finalize_keeps_existing_termination(kind, expected_status):
    """
    Una finalización ya registrada por un nodo no se reescribe, aunque haya errores
    en node_errors; solo determina el estado final ("empty_batch" no es una falla).
    """
    termination = build_termination(kind, "TEST_CODE", "Export", "ImportToDspace", "mensaje")

    updates = finalize_pipeline({"termination": termination, "node_errors": {"Deduplicate": _DEDUP_ERROR}})

    assert updates == {"pipeline_status": expected_status}


@pytest.mark.asyncio
async def test_phase_of_covers_every_subgraph_node():
    """
    Todo nodo de los subgrafos compilados tiene fase asignada en PHASE_OF, para que
    una finalización sintetizada nunca quede con phase="Unknown" al agregar un nodo nuevo.
    """
    expected_phase = {"Ingest": build_ingest_subgraph, "CrosswalkDedup": build_crosswalk_dedup_subgraph,
                      "Export": build_export_subgraph}

    for phase, build in expected_phase.items():
        subgraph = await build()
        for node in subgraph.nodes:
            if node.startswith("__"):
                continue
            assert PHASE_OF.get(node) == phase, f"'{node}' debería pertenecer a la fase '{phase}'"
