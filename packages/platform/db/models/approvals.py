"""
Solicitudes de intervención humana (HITL) de los runs de grafos.

Cuando el grafo se pausa en un `interrupt()`, el worker crea una fila por cada
pregunta pendiente. El checkpoint de LangGraph sigue siendo la verdad para
*reanudar*; esta tabla es la verdad para *quién puede responder y quién
respondió* (decisión D5 de la fase 2).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from packages.platform.db.base import Base


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    # El mismo interrupt no puede registrarse dos veces para un run.
    __table_args__ = (UniqueConstraint("run_id", "interrupt_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.runs.id", ondelete="CASCADE"), index=True)
    # Id del interrupt de LangGraph: se responde con Command(resume={interrupt_id: respuesta}).
    interrupt_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(64))       # HitlRequest.kind, ej.: 'approve_import'
    node: Mapped[str] = mapped_column(String(128))      # nodo que pregunta
    title: Mapped[str] = mapped_column(String(256))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)  # HitlRequest completo (to_payload())
    required_permission: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)  # ver ApprovalStatus
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # HitlResponse enviado
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("app.users.id", ondelete="SET NULL"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
