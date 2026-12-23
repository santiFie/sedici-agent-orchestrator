"""
H10 (D-F del plan de cierre): el grafo principal corre fuera de LangGraph Server.

En producción no hay servidor: el worker compila con `create_graph(checkpointer)` y
reanuda los HITL con `Command(resume=...)` en el mismo `thread_id`. Estos tests usan
el grafo padre real (SetupWorkspace, los tres subgrafos, gates y FinalizePipeline)
con `InMemorySaver`, y llegan a un `interrupt()` con un lote de PDFs vacío
(`PDF_NONE_FOUND`, D3). MinIO es un doble; no hace falta Docker ni LLM.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from packages.bulk_import.graph import create_graph, load_graph


def _empty_minio() -> MagicMock:
    minio = MagicMock()
    minio.bucket_exists.return_value = True
    minio.list_objects.return_value = []
    return minio


def _batch(tmp_path) -> dict:
    return {
        "workspace_dir": str(tmp_path),
        "source_name": "lote_pdf",
        "input_source_type": "pdf_minio",
        "minio_bucket": "importacion",
        "minio_prefix": "vacio/",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("option_id", "kind", "status"),
    [("confirm_empty", "empty_batch", "completed"), ("abort", "human_abort", "failed")],
)
async def test_parent_graph_pauses_and_resumes_with_a_checkpointer(tmp_path, option_id, kind, status):
    """El HITL de un subgrafo pausa el grafo padre y se reanuda en el mismo thread hasta FinalizePipeline."""
    graph = await create_graph(InMemorySaver())
    config = {"configurable": {"thread_id": f"h10-{option_id}"}}

    with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=_empty_minio()):
        paused = await graph.ainvoke(_batch(tmp_path), config)

        (interrupt,) = paused["__interrupt__"]
        assert (interrupt.value["kind"], interrupt.value["node"]) == ("error_review", "ErrorReview[PDFIngest]")
        snapshot = await graph.aget_state(config)
        assert snapshot.next == ("IngestSubgraph",)

        final = await graph.ainvoke(Command(resume={"option_id": option_id}), config)

    assert "__interrupt__" not in final
    assert (final["termination"]["kind"], final["pipeline_status"]) == (kind, status)
    metrics = json.loads((tmp_path / "error_metrics.json").read_text(encoding="utf-8"))
    assert metrics["pipeline_status"] == status


@pytest.mark.asyncio
async def test_without_checkpointer_a_hitl_cannot_be_resumed(tmp_path):
    """Por eso producción necesita `create_graph(checkpointer)`: sin él, la pausa no se puede responder."""
    graph = await create_graph(None)
    config = {"configurable": {"thread_id": "h10-sin-checkpointer"}}

    with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=_empty_minio()):
        paused = await graph.ainvoke(_batch(tmp_path), config)
        assert paused["__interrupt__"]
        with pytest.raises(RuntimeError, match="checkpointer"):
            await graph.ainvoke(Command(resume={"option_id": "abort"}), config)


def test_load_graph_keeps_the_original_cause():
    """`raise ... from exc`: el error de compilación no se pierde detrás del RuntimeError."""
    boom = ValueError("subgrafo roto")
    with patch("packages.bulk_import.graph._get_graph", side_effect=boom), \
         pytest.raises(RuntimeError, match="subgrafo roto") as info:
        load_graph()
    assert info.value.__cause__ is boom
