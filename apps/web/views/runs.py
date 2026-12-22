"""
Runs: listado, lanzamiento del diagnóstico y detalle con progreso en vivo.

El detalle se renderiza completo en el servidor con los eventos que ya
existen. Si el run no terminó, la página abre un stream SSE (`/runs/{id}/stream`)
con `after=<último id renderizado>` y HTMX inserta cada evento nuevo, ya
convertido a HTML por `_render_html`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from fastapi import APIRouter, Depends, Form, Header, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows, import_flows
from apps.api.sse import SSE_HEADERS, resolve_cursor, stream_run_events
from apps.web.rendering import render, render_fragment
from apps.web.views.common import redirect
from packages.platform.auth.dependencies import get_current_user, get_db, require_permission
from packages.platform.approvals import service as approvals
from packages.platform.approvals.models import ApprovalStatus
from packages.platform.auth.models import CurrentUser
from packages.platform.db.models import RunEvent
from packages.platform.imports import BULK_IMPORT_KIND
from packages.platform.rbac.permissions import RUNS_DIAGNOSTIC_RUN
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunEventType, RunStatus

router = APIRouter(prefix="/runs")


def _has_step(event: RunEvent) -> bool:
    # Los nodos fuera de PIPELINE_STEPS (HITL, ingesta) informan step=None: no mueven la barra.
    return event.type == RunEventType.PROGRESS and event.payload.get("step") is not None


def _progress_of(events: list[RunEvent]) -> dict | None:
    progress = [e for e in events if _has_step(e)]
    return progress[-1].payload if progress else None


@router.get("", name="runs_list")
async def runs_list(
    request: Request, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)
) -> Response:
    return render(
        request,
        "runs/list.html",
        {"runs": await flows.list_visible_runs(db, user), "max_steps": flows.MAX_DIAGNOSTIC_STEPS},
    )


@router.post("/diagnostic")
async def launch_diagnostic(
    request: Request,
    steps: int = Form(5),
    fail: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission(RUNS_DIAGNOSTIC_RUN)),
) -> Response:
    try:
        run = await flows.launch_diagnostic(db, user=user, steps=steps, fail=fail)
    except flows.FlowError as exc:
        return render(
            request,
            "runs/list.html",
            {
                "runs": await flows.list_visible_runs(db, user),
                "max_steps": flows.MAX_DIAGNOSTIC_STEPS,
                "error": exc.message,
            },
            status_code=exc.status_code,
        )
    return redirect(request, f"/runs/{run.id}")


@router.get("/{run_id}", name="run_detail")
async def run_detail(
    run_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    try:
        run = await flows.get_visible_run(db, user, run_id)
    except flows.FlowError as exc:
        return render(request, "errors/404.html", {"message": exc.message}, status_code=404)
    events = await runs.list_events(db, run_id)
    is_import = run.kind == BULK_IMPORT_KIND
    pending = []
    artifacts = []
    if is_import:
        pending = [a for a in await approvals.list_for_run(db, run.id) if a.status == ApprovalStatus.PENDING]
        artifacts = await import_flows.list_artifacts(db, user, run.id)
    return render(
        request,
        "runs/detail.html",
        {
            "run": run,
            "events": events,
            "progress": _progress_of(events),
            "last_event_id": events[-1].id if events else 0,
            "is_terminal": RunStatus(run.status).is_terminal,
            "is_import": is_import,
            "pending_approvals": pending,
            "artifacts": artifacts,
        },
    )


def _render_html(event: RunEvent) -> Iterable[tuple[str, str]]:
    """Cada evento se agrega al historial; los de estado y progreso además actualizan su widget."""
    yield "run-event", render_fragment("partials/run_event.html", event=event)
    if event.type == RunEventType.STATUS:
        yield "run-status", render_fragment("partials/run_status.html", status=event.payload.get("status", ""))
    elif _has_step(event):
        yield "run-progress", render_fragment("partials/run_progress.html", progress=event.payload)
    elif event.type == RunEventType.APPROVAL:
        yield "run-approval", render_fragment(
            "partials/run_approval.html",
            approval_id=event.payload.get("approval_id"),
            title=event.payload.get("title", ""),
        )


@router.get("/{run_id}/stream")
async def run_stream(
    run_id: uuid.UUID,
    after: int | None = None,
    last_event_id: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    try:
        await flows.get_visible_run(db, user, run_id)
    except flows.FlowError:
        return Response(status_code=404)
    await db.close()
    return StreamingResponse(
        stream_run_events(run_id, resolve_cursor(last_event_id, after), _render_html),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
