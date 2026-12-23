"""
Gates entre fases del pipeline.

Un gate es la arista condicional que, al terminar una fase, decide si el flujo
continúa a la fase siguiente o se detiene. No maneja errores: solo lee si la
fase dejó una finalización (`termination`) o errores sin resolver (`node_errors`).
"""

from typing import Callable

from packages.bulk_import.state import State
from packages.bulk_import.nodes.termination_node import has_unresolved_errors


def make_phase_gate(next_node: str, stop_node: str) -> Callable[[State], str]:
    """
    Construye el router de un borde entre fases.

    Args:
        next_node: nodo al que se continúa si la fase terminó bien.
        stop_node: nodo al que se corta si la fase dejó una finalización
                   o errores sin resolver (en el grafo padre, "FinalizePipeline").

    Returns:
        Función de routing para `add_conditional_edges`.
    """
    def phase_gate(state: State) -> str:
        if state.get("termination") or has_unresolved_errors(state):
            return stop_node
        return next_node

    return phase_gate
