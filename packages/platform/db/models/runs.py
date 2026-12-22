"""
Runs y su bitácora de eventos.

Un *run* es cualquier ejecución larga que corre en el worker (hoy el
diagnóstico, en la fase 2 el pipeline de importación). Cada avance se
persiste en `run_events`; el endpoint SSE los reenvía al navegador y, si
este se reconecta, los reproduce desde el último id recibido.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from packages.platform.db.base import Base


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(64))             # 'diagnostic', 'bulk_import' (fase 2), ...
    status: Mapped[str] = mapped_column(String(32), index=True)  # ver RunStatus
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.users.id"), index=True)
    input: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    error: Mapped[str | None] = mapped_column(Text)
    # Thread de LangGraph asociado (lo usan los runs de grafos a partir de la fase 2).
    thread_id: Mapped[str | None] = mapped_column(String(128))
    # Último nodo del grafo que empezó a ejecutarse. Lo usa la detección de runs
    # huérfanos: un run que murió dentro de ImportToDspace no se puede retomar.
    current_node: Mapped[str | None] = mapped_column(String(128))
    # Si el botón «Retomar» puede continuarlo desde el último checkpoint.
    resumable: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunEvent(Base):
    __tablename__ = "run_events"
    __table_args__ = (Index("ix_run_events_run_id_id", "run_id", "id"),)

    # El id es global y creciente: sirve como `id:` del evento SSE y como cursor de replay.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app.runs.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
