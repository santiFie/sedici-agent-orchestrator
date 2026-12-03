"""
Intenciones: a dónde sigue el flujo después de que se atiende un error (D21).

Una opción de revisión no conoce nombres de nodos. Devuelve una intención, y el
perfil del nodo que falló la traduce a un nodo concreto:

  - `RETRY`:          re-ejecutar el nodo que falló.
  - `RESUME_AT(p)`:   ir al punto lógico de reanudación `p` (p. ej. "dspace_target").
  - `CONTINUE`:       seguir con el nodo siguiente, sin repetir el que falló.
  - `TERMINATE`:      terminar la fase con una finalización.
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, model_validator


class IntentKind(str, Enum):
    """Tipo de intención."""

    RETRY = "retry"
    RESUME_AT = "resume_at"
    CONTINUE = "continue"
    TERMINATE = "terminate"


class Intent(BaseModel):
    """Intención de una opción. `point` solo se usa con `RESUME_AT`."""

    model_config = ConfigDict(frozen=True)

    kind: IntentKind
    point: Optional[str] = None

    @model_validator(mode="after")
    def _point_only_for_resume(self) -> "Intent":
        if self.kind is IntentKind.RESUME_AT and not self.point:
            raise ValueError("RESUME_AT necesita un punto de reanudación.")
        if self.kind is not IntentKind.RESUME_AT and self.point is not None:
            raise ValueError(f"La intención '{self.kind.value}' no lleva punto de reanudación.")
        return self


RETRY = Intent(kind=IntentKind.RETRY)
CONTINUE = Intent(kind=IntentKind.CONTINUE)
TERMINATE = Intent(kind=IntentKind.TERMINATE)


def resume_at(point: str) -> Intent:
    """Intención de reanudar en un punto lógico declarado en el perfil del nodo."""
    return Intent(kind=IntentKind.RESUME_AT, point=point)
