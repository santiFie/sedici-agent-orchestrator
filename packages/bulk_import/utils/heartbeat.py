"""Señal de vida de un nodo largo, para el `idle_timeout` de su `TimeoutPolicy`."""

from __future__ import annotations

from typing import Callable

from langgraph.runtime import get_runtime


def node_heartbeat() -> Callable[[], None]:
    """
    Función que avisa a LangGraph que el nodo sigue avanzando.

    Fuera de un grafo (llamada directa al nodo, `run_pipeline_until_step`) no hay runtime y la
    función no hace nada.
    """
    try:
        return get_runtime().heartbeat
    except Exception:  # noqa: BLE001 - sin contexto de ejecución de LangGraph
        return lambda: None
