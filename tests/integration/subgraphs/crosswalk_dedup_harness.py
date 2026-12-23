"""
Arnés compartido por los tests de integración del `CrosswalkDedupSubgraph` con el backend real.

Compila el subgrafo real dentro de un grafo padre con `FinalizePipeline` e
`InMemorySaver` (lo que ve el pipeline) y lo corre con `astream(subgraphs=True)`
para registrar por qué nodos pasó, incluido `ErrorReview[Deduplicate]`.

Lo único que se reemplaza es `GenerateSourceCrosswalkConfig`: el config de la
fuente viene en el estado, así no se llama al LLM. El crosswalk, el sanitizer,
el Deduplicador y la reconciliación son los reales.
"""

from __future__ import annotations

import socket
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

import packages.bulk_import.subgraphs.crosswalk_dedup as crosswalk_dedup_module
from packages.bulk_import.nodes.setup_node import setup_workspace
from packages.bulk_import.nodes.termination_node import finalize_pipeline
from packages.bulk_import.state import State
from packages.bulk_import.utils.config import config

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA = PROJECT_ROOT / "tests" / "data" / "crosswalk_dedup"
SEDICI_INPUT = DATA / "repository" / "sedici_input.csv"
DOAJ_CSV = DATA / "raw" / "Doaj.csv"
DOAJ_CONFIG = DATA / "raw" / "crosswalk_config_unlp_doaj.json"
OAIDC_CSV = DATA / "dedup_benchmarks" / "oaidc_input.csv"
OAIDC_CONFIG = DATA / "configs" / "crosswalk_config_oaidc.json"

REVIEW_NODE = "ErrorReview[Deduplicate]"


def _reachable(url: str) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 80), timeout=2):
            return True
    except OSError:
        return False


requires_backend = pytest.mark.skipif(
    not _reachable(config.CROSSWALK_API_URL), reason="El backend de Crosswalk/Deduplicador no está levantado",
)


class PipelineRun:
    """
    Un thread del grafo: `await run(value)` invoca o reanuda y devuelve el estado final del padre.

    Con `stream=True` (por defecto) corre con `astream(subgraphs=True)` y registra los nodos
    visitados; con `stream=False` usa `ainvoke` y solo registra el `interrupt`.
    """

    def __init__(self, graph, state: dict) -> None:
        self.graph = graph
        self.state = state
        self.config = {"configurable": {"thread_id": f"it-{uuid.uuid4().hex[:8]}"}}
        self.visited: list[str] = []
        self.interrupt: Optional[dict] = None

    async def __call__(self, value: Any, stream: bool = True) -> dict:
        self.interrupt = None
        if not stream:
            result = await self.graph.ainvoke(value, self.config)
            interrupts = result.get("__interrupt__")
            self.interrupt = interrupts[0].value if interrupts else None
            return self.graph.get_state(self.config).values
        async for _namespace, update in self.graph.astream(
            value, self.config, subgraphs=True, stream_mode="updates",
        ):
            for node, payload in update.items():
                if node == "__interrupt__":
                    self.interrupt = payload[0].value
                else:
                    self.visited.append(node)
        return self.graph.get_state(self.config).values

    def paused_error(self, node: str = "Deduplicate"):
        """Error abierto en el subgrafo pausado (todavía no se volcó al padre)."""
        (task,) = self.graph.get_state(self.config, subgraphs=True).tasks
        return task.state.values["node_errors"][node]


async def build_pipeline(
    monkeypatch,
    workspace: Path,
    source_csv: Path,
    source_config: Path,
    after_sanitizer: Optional[Callable[[dict, dict], None]] = None,
) -> PipelineRun:
    """
    Arma el grafo y el estado inicial para `source_csv`.

    `after_sanitizer(state, updates)` corre después del `PreDedupSanitizer` real:
    sirve para simular lo que el sanitizer no previó (alterar una copia) o para
    cambiar la configuración justo antes de `Deduplicate`.
    """

    async def no_llm_config(state: dict) -> dict:
        return {}

    monkeypatch.setattr(crosswalk_dedup_module, "generate_source_crosswalk_config", no_llm_config)

    if after_sanitizer is not None:
        real_sanitizer = crosswalk_dedup_module.pre_dedup_sanitizer

        def sanitizer(state: dict) -> dict:
            updates = real_sanitizer(state)
            after_sanitizer({**state, **updates}, updates)
            return updates

        monkeypatch.setattr(crosswalk_dedup_module, "pre_dedup_sanitizer", sanitizer)

    parent = StateGraph(State)
    parent.add_node("CrosswalkDedupSubgraph", await crosswalk_dedup_module.build_crosswalk_dedup_subgraph())
    parent.add_node("FinalizePipeline", finalize_pipeline)
    parent.add_edge(START, "CrosswalkDedupSubgraph")
    parent.add_edge("CrosswalkDedupSubgraph", "FinalizePipeline")
    parent.add_edge("FinalizePipeline", END)
    graph = parent.compile(checkpointer=InMemorySaver())

    workspace.mkdir(parents=True, exist_ok=True)
    state = {
        "source_name": workspace.name,
        "workspace_dir": str(workspace),
        "input_source_type": "csv",
        "enrichment_enabled": False,
        "source_csv_path": str(source_csv),
        "source_crosswalk_config": str(source_config),
        "repository_csv_path": str(SEDICI_INPUT),
        "node_errors": {},
    }
    state.update(setup_workspace(state))
    return PipelineRun(graph, state)
