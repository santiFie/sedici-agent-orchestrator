"""Endpoints JSON de runs: lanzar, listar, consultar y seguir eventos por SSE."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.api.sse import SSE_HEADERS, resolve_cursor, stream_run_events
from packages.platform.auth.dependencies import get_current_user, get_db, require_permission
from packages.platform.auth.models import CurrentUser
from packages.platform.db.models import RunEvent
from packages.platform.rbac.permissions import RUNS_DIAGNOSTIC_RUN
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunEventOut, RunOut

router = APIRouter(prefix="/runs", tags=["runs"])


class DiagnosticIn(BaseModel):
    steps: int = Field(default=5, ge=1, le=flows.MAX_DIAGNOSTIC_STEPS)
    fail: bool = False


class RunDetailOut(RunOut):
    events: list[RunEventOut]


def _http_error(exc: flows.FlowError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


@router.post("/diagnostic", response_model=RunOut, status_code=202)
async def launch_diagnostic(
    body: DiagnosticIn,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission(RUNS_DIAGNOSTIC_RUN)),
) -> RunOut:
    """Encola un run de diagnóstico. Responde 202: el run corre en el worker."""
    try:
        run = await flows.launch_diagnostic(db, user=user, steps=body.steps, fail=body.fail)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return RunOut.model_validate(run, from_attributes=True)


@router.get("", response_model=list[RunOut])
async def list_runs(db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)) -> list[RunOut]:
    """Runs propios, o de todos si el usuario tiene `runs:view_all`."""
    return [RunOut.model_validate(r, from_attributes=True) for r in await flows.list_visible_runs(db, user)]


@router.get("/{run_id}", response_model=RunDetailOut)
async def get_run(
    run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)
) -> RunDetailOut:
    try:
        run = await flows.get_visible_run(db, user, run_id)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    events = await runs.list_events(db, run_id)
    return RunDetailOut(
        **RunOut.model_validate(run, from_attributes=True).model_dump(),
        events=[RunEventOut.model_validate(e, from_attributes=True) for e in events],
    )


def _render_json(event: RunEvent) -> Iterable[tuple[str, str]]:
    yield event.type, RunEventOut.model_validate(event, from_attributes=True).model_dump_json()


@router.get("/{run_id}/events")
async def run_events(
    run_id: uuid.UUID,
    after: int | None = None,
    last_event_id: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """
    Stream SSE de los eventos del run.

    Reproduce los eventos con id mayor al cursor (`Last-Event-ID` o `?after=`)
    y sigue en vivo hasta que el run termina (`event: close`). Cada mensaje
    tiene `event: <tipo>` y `data: <RunEventOut en JSON>`.
    """
    try:
        await flows.get_visible_run(db, user, run_id)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    # La sesión del request no se usa durante el stream: el generador abre las suyas.
    await db.close()
    cursor = resolve_cursor(last_event_id, after)
    return StreamingResponse(
        stream_run_events(run_id, cursor, _render_json), media_type="text/event-stream", headers=SSE_HEADERS
    )
