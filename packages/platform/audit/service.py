"""Registro de eventos de auditoría."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.db.models import AuditEvent


async def record(
    session: AsyncSession,
    action: str,
    *,
    actor_id: uuid.UUID | None = None,
    target: str | None = None,
    data: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> None:
    """Agrega un evento a la bitácora (se confirma con la transacción del llamador)."""
    session.add(
        AuditEvent(actor_id=actor_id, action=action, target=target, data=data or {}, ip_address=ip_address)
    )


async def list_recent(session: AsyncSession, limit: int = 100) -> list[AuditEvent]:
    stmt = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())
