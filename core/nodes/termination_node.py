"""
Nodo FinalizePipeline — cierre del pipeline.

Es el único destino de los gates entre fases y el último nodo del flujo normal.
Fija `pipeline_status` según la finalización registrada en el estado y, si una
fase terminó con un error abierto en `node_errors` pero sin finalización, lo
cierra como `unresolved` conservando su code (D4). Ese caso es el hallazgo H1:
un subgrafo que llega a su END con un error pendiente.
"""

from __future__ import annotations

import logging
from typing import Any, get_args

from langsmith import traceable

from core.errors.profiles import UNKNOWN_PHASE, phase_map
from core.errors.report import close_unresolved, trace_error
from core.state import PipelineTermination

logger = logging.getLogger(__name__)

# Tipos de finalización válidos, tomados del contrato del estado
_TERMINATION_KINDS: tuple[str, ...] = get_args(PipelineTermination.__annotations__["kind"])

# Fase a la que pertenece cada nodo. La fuente es el registro de perfiles (D11).
PHASE_OF: dict[str, str] = phase_map()


def phase_of(node: str) -> str:
    """Fase a la que pertenece un nodo, o "Unknown" si no está registrado."""
    return PHASE_OF.get(node, UNKNOWN_PHASE)


def build_termination(
    kind: str,
    code: str,
    phase: str,
    node: str,
    message: str,
) -> PipelineTermination:
    """
    Construye una finalización de fase validando su tipo.

    Raises:
        ValueError: si `kind` no es "fatal", "human_abort" ni "empty_batch".
    """
    if kind not in _TERMINATION_KINDS:
        raise ValueError(
            f"Tipo de finalización inválido: '{kind}'. Valores válidos: {', '.join(_TERMINATION_KINDS)}"
        )
    return PipelineTermination(kind=kind, code=code, phase=phase, node=node, message=message)


def has_unresolved_errors(state: dict) -> bool:
    """
    Indica si quedan errores abiertos en `node_errors`.

    Un nodo que resuelve su error borra la clave (`clear_error`).
    """
    return any(state.get("node_errors", {}).values())


@traceable(name="FinalizePipeline", run_type="chain")
def finalize_pipeline(state: dict) -> dict[str, Any]:
    """
    Cierre del pipeline: fija `pipeline_status` a partir de la finalización.

      - Sin finalización ni errores pendientes → "completed".
      - Errores abiertos sin finalización      → el primero se cierra como
                                                 `unresolved`, con su code → "failed".
      - Finalización "empty_batch"             → "completed".
      - Finalización "fatal" o "human_abort"   → "failed".
    """
    updates: dict[str, Any] = {}
    termination = state.get("termination")

    if termination is None and has_unresolved_errors(state):
        pending = [err for err in state["node_errors"].values() if err]
        termination = close_unresolved(pending[0], by="FinalizePipeline")
        trace_error(termination["cause"])
        if len(pending) > 1:
            logger.warning(
                "[FinalizePipeline] Otros errores abiertos al cerrar: %s",
                ", ".join(f"{err.node}: {err.code}" for err in pending[1:]),
            )
        updates["termination"] = termination

    if termination is None:
        updates["pipeline_status"] = "completed"
        logger.info("[FinalizePipeline] Pipeline completado sin finalizaciones.")
        return updates

    status = "completed" if termination["kind"] == "empty_batch" else "failed"
    updates["pipeline_status"] = status
    logger.warning(
        "[FinalizePipeline] Pipeline detenido en la fase '%s' (nodo '%s'): %s [%s] → %s",
        termination["phase"], termination["node"], termination["code"], termination["kind"], status,
    )
    return updates
