"""Página de inicio: resumen de runs del usuario."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.web.rendering import render
from packages.platform.auth.dependencies import get_current_user, get_db
from packages.platform.auth.models import CurrentUser
from packages.platform.rbac.permissions import RUNS_VIEW_ALL
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunStatus

router = APIRouter()


@router.get("/", name="home")
async def home(request: Request, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)) -> Response:
    scope_all = user.has_permission(RUNS_VIEW_ALL)
    counts = await runs.count_runs_by_status(db, created_by=None if scope_all else user.id)
    recent = await flows.list_visible_runs(db, user, limit=5)
    return render(
        request,
        "home.html",
        {"counts": counts, "statuses": list(RunStatus), "recent_runs": recent, "scope_all": scope_all},
    )
