"""
Operaciones sobre `approval_requests`.

El worker crea las solicitudes cuando el grafo se pausa; la api las resuelve.
Resolver es un `UPDATE ... WHERE status = 'pending'` atómico: si dos personas
responden a la vez, solo una gana y la otra recibe un error.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.approvals.models import ApprovalStatus, required_permission
from packages.platform.db.models import ApprovalRequest, Run
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunEventType


@dataclass(frozen=True)
class PendingInterrupt:
    """Un interrupt tomado del stream del grafo: su id y el `HitlRequest` serializado."""

    interrupt_id: str
    payload: dict[str, Any]


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def supersede_pending(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    keep_interrupt_ids: Iterable[str] = (),
) -> None:
    """Las preguntas que seguían pendientes de un run ya no se pueden responder."""
    keep = list(keep_interrupt_ids)
    stmt = (
        update(ApprovalRequest)
        .where(ApprovalRequest.run_id == run_id, ApprovalRequest.status == ApprovalStatus.PENDING)
    )
    if keep:
        stmt = stmt.where(ApprovalRequest.interrupt_id.not_in(keep))
    await session.execute(stmt.values(status=ApprovalStatus.SUPERSEDED))


async def create_pending(
    session: AsyncSession,
    run: Run,
    interrupts: Iterable[PendingInterrupt],
) -> list[ApprovalRequest]:
    """
    Registra las preguntas de una pausa y avisa con un evento `approval` cada una.

    Las pendientes anteriores del run que no correspondan a esta pausa pasan a
    `superseded`. Si un `(run_id, interrupt_id)` ya estaba en `pending`, se
    reutiliza en lugar de duplicarlo (idempotente).
    """
    items = list(interrupts)
    new_ids = [item.interrupt_id for item in items]
    await supersede_pending(session, run.id, keep_interrupt_ids=new_ids)
    existing_by_iid: dict[str, ApprovalRequest] = {}
    if new_ids:
        stmt = select(ApprovalRequest).where(
            ApprovalRequest.run_id == run.id,
            ApprovalRequest.interrupt_id.in_(new_ids),
        )
        existing_by_iid = {row.interrupt_id: row for row in (await session.scalars(stmt)).all()}

    created: list[ApprovalRequest] = []
    for item in items:
        existing = existing_by_iid.get(item.interrupt_id)
        if existing is not None and existing.status == ApprovalStatus.PENDING:
            created.append(existing)
            continue
        kind = str(item.payload.get("kind", "unknown"))
        approval = ApprovalRequest(
            run_id=run.id,
            interrupt_id=item.interrupt_id,
            kind=kind,
            node=str(item.payload.get("node", "")),
            title=str(item.payload.get("title", kind))[:256],
            payload=item.payload,
            required_permission=required_permission(kind),
            status=ApprovalStatus.PENDING,
        )
        session.add(approval)
        await session.flush()
        await runs.append_event(
            session,
            run.id,
            RunEventType.APPROVAL,
            {"approval_id": str(approval.id), "kind": kind, "title": approval.title},
        )
        created.append(approval)
    return created


async def get_resolved_responses(
    session: AsyncSession,
    run_id: uuid.UUID,
    interrupt_ids: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """
    Respuestas ya confirmadas (`resolved`) para los `interrupt_id` indicados de un run.

    La usa `pipeline_runner` al «Retomar» si el checkpoint de LangGraph quedó
    pausado en un HITL cuya respuesta ya se guardó en la plataforma.
    """
    ids = list(interrupt_ids)
    if not ids:
        return {}
    stmt = select(ApprovalRequest).where(
        ApprovalRequest.run_id == run_id,
        ApprovalRequest.interrupt_id.in_(ids),
        ApprovalRequest.status == ApprovalStatus.RESOLVED,
        ApprovalRequest.response.is_not(None),
    )
    rows = (await session.scalars(stmt)).all()
    return {row.interrupt_id: row.response for row in rows if row.response is not None}


async def get(session: AsyncSession, approval_id: uuid.UUID) -> ApprovalRequest | None:
    return await session.get(ApprovalRequest, approval_id)


async def list_pending(
    session: AsyncSession,
    *,
    permissions: Iterable[str],
    created_by: uuid.UUID | None,
    limit: int = 100,
) -> list[tuple[ApprovalRequest, Run]]:
    """
    Pendientes que se pueden resolver con `permissions`.

    `created_by` limita a los runs de ese usuario (quien no tiene `runs:view_all`);
    `None` incluye los de todos.
    """
    stmt = (
        select(ApprovalRequest, Run)
        .join(Run, Run.id == ApprovalRequest.run_id)
        .where(
            ApprovalRequest.status == ApprovalStatus.PENDING,
            ApprovalRequest.required_permission.in_(list(permissions)),
        )
        .order_by(ApprovalRequest.created_at)
        .limit(limit)
    )
    if created_by is not None:
        stmt = stmt.where(Run.created_by == created_by)
    return [(approval, run) for approval, run in (await session.execute(stmt)).all()]


async def list_for_run(session: AsyncSession, run_id: uuid.UUID) -> list[ApprovalRequest]:
    stmt = select(ApprovalRequest).where(ApprovalRequest.run_id == run_id).order_by(ApprovalRequest.created_at)
    return list((await session.scalars(stmt)).all())


async def resolve(
    session: AsyncSession,
    approval: ApprovalRequest,
    *,
    resolved_by: uuid.UUID,
    response: dict[str, Any],
) -> bool:
    """Marca la solicitud como resuelta. Devuelve False si ya no estaba pendiente."""
    result = await session.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == approval.id, ApprovalRequest.status == ApprovalStatus.PENDING)
        .values(
            status=ApprovalStatus.RESOLVED,
            response=response,
            resolved_by=resolved_by,
            resolved_at=_now(),
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return False
    await session.refresh(approval)
    return True


async def cancel_for_run(session: AsyncSession, run_id: uuid.UUID) -> None:
    await session.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.run_id == run_id, ApprovalRequest.status == ApprovalStatus.PENDING)
        .values(status=ApprovalStatus.CANCELLED)
    )


async def count_pending(session: AsyncSession, run_id: uuid.UUID) -> int:
    stmt = select(ApprovalRequest.id).where(
        ApprovalRequest.run_id == run_id, ApprovalRequest.status == ApprovalStatus.PENDING
    )
    return len((await session.scalars(stmt)).all())
