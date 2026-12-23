"""
Contrato único de error del pipeline (`ErrorContract`, H4).

Un `ErrorContract` es un **hecho**: qué nodo falló, con qué code, de qué
categoría y con qué evidencia. No es una decisión (eso es `PipelineTermination`,
D4) ni una pantalla (eso es el `HitlRequest` que se arma en la revisión, D14).

No confundir con `langgraph.errors.NodeError`, el `dataclass(node, error)` que
LangGraph le pasa al `error_handler` (D1). El handler traduce uno al otro.

Los constructores (`build_error`, `escalate`, `report`, ...) están en
`packages.bulk_import.errors.report`, para que el catálogo pueda importar estos tipos sin ciclos.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field


class ErrorCategory(str, Enum):
    """
    Nivel de escalamiento de un error (D2, D10).

    El orden es el del escalamiento monótono:
    `transient → agent_recoverable → human_recoverable → fatal/unresolved`.
    `unresolved` es un error que llegó abierto al final de su fase.
    """

    TRANSIENT = "transient"
    AGENT_RECOVERABLE = "agent_recoverable"
    HUMAN_RECOVERABLE = "human_recoverable"
    FATAL = "fatal"
    UNRESOLVED = "unresolved"


# Nivel de cada categoría: el escalamiento solo puede subir (D10)
CATEGORY_LEVEL: dict[ErrorCategory, int] = {
    ErrorCategory.TRANSIENT: 0,
    ErrorCategory.AGENT_RECOVERABLE: 1,
    ErrorCategory.HUMAN_RECOVERABLE: 2,
    ErrorCategory.FATAL: 3,
    ErrorCategory.UNRESOLVED: 3,
}

# Categorías que cierran el error: no hay nivel siguiente
TERMINAL_CATEGORIES: frozenset[ErrorCategory] = frozenset(
    {ErrorCategory.FATAL, ErrorCategory.UNRESOLVED}
)


class Escalation(BaseModel):
    """Un paso del escalamiento: quién subió el error de nivel y por qué."""

    model_config = ConfigDict(frozen=True)

    from_category: ErrorCategory
    to_category: ErrorCategory
    by: str        # nodo o componente que escaló (p. ej. "error_handler", "ErrorReview[Deduplicate]")
    reason: str    # motivo estable (p. ej. "retries_exhausted", "agent_failed")
    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ErrorContract(BaseModel):
    """
    Error abierto o cerrado de un nodo.

    Los campos fijos (`node`, `code`, `category`, `message`, `escalations`,
    `occurred_at`) son los que leen las métricas y `termination` (regla 6 de P3).
    `context` es la evidencia, validada contra el `context_model` del code.
    """

    model_config = ConfigDict(frozen=True)

    node: str
    code: str
    category: ErrorCategory
    message: str
    context: dict[str, Any] = Field(default_factory=dict)
    escalations: tuple[Escalation, ...] = ()
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_terminal(self) -> bool:
        """True si la categoría cierra el error (fatal o unresolved)."""
        return self.category in TERMINAL_CATEGORIES


def merge_node_errors(
    current: Optional[Mapping[str, ErrorContract]],
    update: Optional[Mapping[str, Optional[ErrorContract]]],
) -> dict[str, ErrorContract]:
    """
    Reducer de `State.node_errors` (D6).

    Combina por clave: un valor `None` borra el error de ese nodo y cualquier
    otro lo agrega o lo reemplaza. Así cada nodo toca solo su propia clave.
    """
    merged = dict(current or {})
    for node, err in (update or {}).items():
        if err is None:
            merged.pop(node, None)
        else:
            merged[node] = err
    return merged
