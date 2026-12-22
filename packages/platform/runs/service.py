"""
Operaciones sobre runs y eventos.

Es la única API con la que el worker (y la api) escriben el estado de una
ejecución. `append_event` inserta el evento y emite `pg_notify` en la misma
transacción: los clientes SSE solo se enteran de eventos que ya están
confirmados en la base, por eso el replay nunca pierde ni duplica eventos.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.db.models import Run, RunEvent
from packages.platform.runs.models import RunEventType, RunStatus

# Canal de LISTEN/NOTIFY. El payload del NOTIFY es solo el run_id: el
# contenido del evento se lee de la tabla (NOTIFY limita el payload a 8 KB).
RUN_EVENTS_CHANNEL = "run_events"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def create_run(
    session: AsyncSession,
    *,
    kind: str,
    created_by: uuid.UUID,
    input: dict[str, Any] | None = None,
) -> Run:
    run = Run(kind=kind, status=RunStatus.QUEUED, created_by=created_by, input=input or {})
    session.add(run)
    await session.flush()
    await append_event(session, run.id, RunEventType.STATUS, {"status": RunStatus.QUEUED})
    return run


async def append_event(
    session: AsyncSession,
    run_id: uuid.UUID,
    type: RunEventType,
    payload: dict[str, Any] | None = None,
) -> RunEvent:
    """Persiste un evento y avisa por NOTIFY (se entrega recién al hacer commit)."""
    event = RunEvent(run_id=run_id, type=type, payload=payload or {})
    session.add(event)
    await session.flush()
    await session.execute(
        text("SELECT pg_notify(:channel, :run_id)"),
        {"channel": RUN_EVENTS_CHANNEL, "run_id": str(run_id)},
    )
    return event


async def _set_status(session: AsyncSession, run: Run, status: RunStatus, **extra: Any) -> None:
    run.status = status
    await append_event(session, run.id, RunEventType.STATUS, {"status": status, **extra})


async def mark_running(session: AsyncSession, run: Run) -> None:
    # Al reanudar tras un HITL se conserva el inicio original
    run.started_at = run.started_at or _now()
    await _set_status(session, run, RunStatus.RUNNING)


async def finish_run(session: AsyncSession, run: Run, result: dict[str, Any] | None = None) -> None:
    if result is not None:
        await append_event(session, run.id, RunEventType.RESULT, result)
    run.finished_at = _now()
    await _set_status(session, run, RunStatus.SUCCEEDED)


async def fail_run(session: AsyncSession, run: Run, message: str, *, resumable: bool = False) -> None:
    """Termina el run con error. `resumable=True` habilita «Retomar» desde el último checkpoint."""
    run.error = message
    run.finished_at = _now()
    run.resumable = resumable
    await append_event(session, run.id, RunEventType.ERROR, {"message": message})
    await _set_status(session, run, RunStatus.FAILED)


async def mark_waiting(session: AsyncSession, run: Run) -> None:
    """El grafo quedó pausado en un HITL: el job termina y el run espera."""
    await _set_status(session, run, RunStatus.WAITING_APPROVAL)


async def cancel_run(session: AsyncSession, run: Run, message: str) -> None:
    run.error = message
    run.finished_at = _now()
    run.resumable = False
    await append_event(session, run.id, RunEventType.LOG, {"message": message})
    await _set_status(session, run, RunStatus.CANCELLED)


async def interrupt_run(session: AsyncSession, run: Run, message: str, *, resumable: bool) -> None:
    """El worker murió en medio del run (lo detecta el worker liviano)."""
    run.error = message
    run.finished_at = _now()
    run.resumable = resumable
    await append_event(session, run.id, RunEventType.ERROR, {"message": message})
    await _set_status(session, run, RunStatus.INTERRUPTED if resumable else RunStatus.FAILED)


async def requeue(session: AsyncSession, run: Run, *, reason: str) -> None:
    """Vuelve a poner en cola un run (reanudar tras un HITL o «Retomar»)."""
    run.error = None
    run.finished_at = None
    run.resumable = False
    await _set_status(session, run, RunStatus.QUEUED, reason=reason)


async def set_current_node(session: AsyncSession, run: Run, node: str) -> None:
    run.current_node = node


async def get_run(session: AsyncSession, run_id: uuid.UUID) -> Run | None:
    return await session.get(Run, run_id)


async def get_run_for_update(session: AsyncSession, run_id: uuid.UUID) -> Run | None:
    """
    El run con la fila bloqueada hasta el fin de la transacción (`SELECT ... FOR UPDATE`).

    Lo usan quienes deciden el estado final de un run en paralelo (el worker que
    cierra un tramo y `detect_orphan_runs`): el segundo espera al primero y ve
    el estado que dejó, en vez de pisarlo.
    """
    return await session.get(Run, run_id, with_for_update=True, populate_existing=True)


async def list_runs(
    session: AsyncSession,
    *,
    created_by: uuid.UUID | None = None,
    limit: int = 50,
) -> list[Run]:
    """Runs más recientes primero. `created_by=None` devuelve los de todos."""
    stmt = select(Run).order_by(Run.created_at.desc()).limit(limit)
    if created_by is not None:
        stmt = stmt.where(Run.created_by == created_by)
    return list((await session.scalars(stmt)).all())


async def list_events(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    after_id: int = 0,
) -> list[RunEvent]:
    """Eventos de un run con id mayor a `after_id`, en orden (sirve para el replay SSE)."""
    stmt = (
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.id > after_id)
        .order_by(RunEvent.id)
    )
    return list((await session.scalars(stmt)).all())


async def count_runs_by_status(session: AsyncSession, created_by: uuid.UUID | None = None) -> dict[str, int]:
    stmt = select(Run.status, func.count()).group_by(Run.status)
    if created_by is not None:
        stmt = stmt.where(Run.created_by == created_by)
    return {status: count for status, count in (await session.execute(stmt)).all()}
