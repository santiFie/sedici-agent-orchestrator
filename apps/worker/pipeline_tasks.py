"""
Tareas del pipeline de importación. Solo las carga el worker-pipeline (imagen 2).

Importan `packages.bulk_import`: nunca se importan desde la api ni desde el worker liviano
(imagen 1), que no tienen las dependencias del pipeline. La api las encola por
nombre (`BULK_IMPORT_START_TASK`, `BULK_IMPORT_RESUME_TASK`).

Las dos tareas usan `lock=f"run:{run_id}"` al encolarse (ver apps/api/flows.py):
nunca corren a la vez dos tramos del mismo run.
"""

from __future__ import annotations

import importlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from apps.worker.pipeline_runner import run_segment
from packages.platform.queue import (
    BULK_IMPORT_QUEUE,
    BULK_IMPORT_RESUME_TASK,
    BULK_IMPORT_START_TASK,
    queue_app,
)


def _import_core_graph() -> Any:
    """
    Importa `packages.bulk_import.graph` en un hilo aparte.

    `packages/bulk_import/graph.py` compila el grafo al importarse (`graph = load_graph()`, lo
    usa `langgraph.json`) con `loop.run_until_complete(...)`. Procrastinate carga
    esta app dentro de su event loop, que ya está corriendo, y ahí
    `run_until_complete` falla («This event loop is already running»). En un hilo
    sin loop, `load_graph()` crea el suyo y la importación funciona.
    """
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(importlib.import_module, "packages.bulk_import.graph").result()


_core_graph = _import_core_graph()
STEP_NAMES = _core_graph.get_step_node_names()


async def _pipeline_graph(checkpointer: Any) -> Any:
    """El grafo de packages/bulk_import/graph.py compilado con el checkpointer de Postgres."""
    return await _core_graph.create_graph(checkpointer)


@queue_app.task(name=BULK_IMPORT_START_TASK, queue=BULK_IMPORT_QUEUE)
async def bulk_import_start(run_id: str, user_id: str) -> None:
    """Primer tramo: arma el input desde `run.input` y ejecuta hasta la primera pausa o el final."""
    await run_segment(run_id, user_id, resume=None, start=True, graph_factory=_pipeline_graph, step_names=STEP_NAMES)


@queue_app.task(name=BULK_IMPORT_RESUME_TASK, queue=BULK_IMPORT_QUEUE)
async def bulk_import_resume(run_id: str, user_id: str, resume: dict[str, Any] | None = None) -> None:
    """
    Tramos siguientes.

    `resume = {interrupt_id: respuesta}` tras resolver un HITL; `None` para
    «Retomar» desde el último checkpoint después de una falla o una caída.
    """
    await run_segment(
        run_id, user_id, resume=resume, start=False, graph_factory=_pipeline_graph, step_names=STEP_NAMES
    )
