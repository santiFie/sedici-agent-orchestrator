"""
Eventos de recuperación: la materia prima de las métricas de la §4.11 (D-E del plan de cierre).

Cada vez que un mecanismo atiende un error se agrega un `RecoveryEvent` a
`State.recovery_events` (reducer `merge_recovery_events`). `packages/bulk_import/errors/metrics.py`
calcula las métricas a partir de esa lista, y `FinalizePipeline` la guarda en
`runs/<lote>/error_metrics.json`.

Niveles (§4.1): 0 = reintento automático, 1 = agente de recuperación, 2 = operador
(HITL), 3 = fatal o sin resolver. Hoy no hay agente de N1 (D16/D17), así que
ningún evento tiene nivel 1.

Quién emite cada resultado (`outcome`):

  | outcome      | nivel | emisor                                                          |
  |--------------|-------|-----------------------------------------------------------------|
  | `reported`   | 0-2   | `report()`: un error abierto, con el nivel que lo va a atender  |
  | `fatal`      | 3     | `report()`: un error fatal                                      |
  | `resolved`   | 0     | wiring: el nodo terminó bien después de reintentos de su        |
  |              |       | `RetryPolicy`; `PDFIngest`: un PDF salió con reintentos         |
  | `quarantined`| 0     | `PDFIngest`: un PDF fue a la cuarentena                         |
  | `escalated`  | 0     | `error_handler`: un transitorio agotó los reintentos            |
  | `retried`    | 2     | `ErrorReview`: el operador eligió reintentar o reanudar         |
  | `continued`  | 2     | `ErrorReview`: el operador eligió seguir sin repetir el nodo    |
  | `aborted`    | 2     | `ErrorReview`: el operador canceló el lote                      |
  | `empty_batch`| 2     | `ErrorReview`: el operador confirmó que el lote está vacío      |
  | `resolved`   | 2     | wiring: el nodo revisado terminó bien después de `retried`      |
  | `unresolved` | 3     | `FinalizePipeline`: un error quedó abierto al final de su fase  |

Cada evento también etiqueta la traza actual de LangSmith con
`recovery.level:<n>` y `recovery.outcome:<x>`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Optional, Sequence

from langsmith.run_helpers import get_current_run_tree
from pydantic import BaseModel, ConfigDict, Field

RecoveryOutcome = Literal[
    "reported", "resolved", "escalated", "quarantined", "retried", "continued",
    "aborted", "empty_batch", "fatal", "unresolved",
]


class RecoveryEvent(BaseModel):
    """Un paso de la recuperación de un error."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex)  # para que el reducer no lo duplique
    node: str
    code: Optional[str] = None   # None si el error no llegó a clasificarse (lo absorbió la RetryPolicy)
    level: int = Field(ge=0, le=3)
    outcome: RecoveryOutcome
    at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    attempts: Optional[int] = None         # intentos del nivel 0
    error_at: Optional[datetime] = None    # cuándo ocurrió el error que se revisa (nivel 2)
    duration_s: Optional[float] = None     # tiempo desde `error_at` hasta resolverse (nivel 2)


def recovery_event(
    node: str,
    level: int,
    outcome: RecoveryOutcome,
    code: Optional[str] = None,
    **extra: Any,
) -> RecoveryEvent:
    """Arma un evento y etiqueta con él la traza actual de LangSmith (fuera de una traza no hace nada)."""
    event = RecoveryEvent(node=node, code=code, level=level, outcome=outcome, **extra)
    run = get_current_run_tree()
    if run is not None:
        run.add_tags([f"recovery.level:{level}", f"recovery.outcome:{outcome}"])
        run.add_metadata({"recovery_level": level, "recovery_outcome": outcome, "recovery_code": code})
    return event


def merge_recovery_events(
    current: Optional[Sequence[RecoveryEvent]],
    update: Optional[Sequence[RecoveryEvent]],
) -> list[RecoveryEvent]:
    """
    Reducer de `State.recovery_events`: agrega los eventos nuevos, sin repetir ids.

    No alcanza con `operator.add`: un subgrafo compilado devuelve al padre su estado entero,
    con los eventos que recibió, y se duplicarían en cada borde de subgrafo.
    """
    merged = list(current or [])
    seen = {event.id for event in merged}
    for event in update or []:
        if event.id not in seen:
            merged.append(event)
            seen.add(event.id)
    return merged


def with_events(update: Mapping[str, Any], events: Sequence[RecoveryEvent]) -> dict[str, Any]:
    """Suma `events` a los `recovery_events` que ya tenga un update del estado."""
    if not events:
        return dict(update)
    return {**update, "recovery_events": [*update.get("recovery_events", []), *events]}


def last_event(state: Mapping[str, Any], node: str) -> Optional[RecoveryEvent]:
    """El último evento de `node`, o None."""
    for event in reversed(state.get("recovery_events") or []):
        if event.node == node:
            return event
    return None
