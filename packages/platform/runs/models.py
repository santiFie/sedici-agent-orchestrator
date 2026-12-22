"""
Contrato de runs y eventos compartido por api, worker y web.

Los payloads se validan con Pydantic antes de persistirse, así el worker
no puede escribir un evento que el frontend no sepa mostrar.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    # El grafo quedó en un interrupt() esperando que alguien resuelva un HITL.
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # El operador canceló el run (en un HITL o desde la web, mientras esperaba).
    CANCELLED = "cancelled"
    # El worker murió en medio del run (sin heartbeat). Se puede retomar.
    INTERRUPTED = "interrupted"

    @property
    def is_terminal(self) -> bool:
        """
        El run ya no avanza solo: el stream SSE se cierra.

        `failed` e `interrupted` pueden volver a `queued` con «Retomar» si el
        run es `resumable`.
        """
        return self in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.INTERRUPTED)


class RunEventType(StrEnum):
    STATUS = "status"        # cambio de estado del run: {"status": ...}
    LOG = "log"              # mensaje libre: {"message": ...}
    PROGRESS = "progress"    # avance: {"step": n, "total": m, "message": ...}
    RESULT = "result"        # resultado final: datos arbitrarios del run
    ERROR = "error"          # error terminal: {"message": ...}
    APPROVAL = "approval"    # nuevo HITL pendiente: {"approval_id", "kind", "title"}
    # paso de recuperación de un error del pipeline (spec 015):
    # {"node", "phase", "level", "outcome", "code", "count", "attempts", "duration_s", "message"}
    RECOVERY = "recovery"


class RunEventOut(BaseModel):
    """Evento tal como lo ve un cliente (JSON o SSE)."""

    id: int
    run_id: UUID
    type: RunEventType
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RunOut(BaseModel):
    id: UUID
    kind: str
    status: RunStatus
    created_by: UUID
    input: dict[str, Any]
    error: str | None
    resumable: bool = False
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
