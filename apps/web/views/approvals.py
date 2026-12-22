"""
Bandeja HITL: lista de pendientes y vista genérica de una solicitud.

Cualquier HITL del pipeline se dibuja con la misma vista: los bloques de
evidencia (`evidence`) con un parcial por tipo y un formulario por opción,
generado desde su `fields_schema` (ver apps/web/hitl_forms.py).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from apps.api import import_flows
from apps.api.deps import client_ip
from apps.api.flows import FlowError
from apps.web.rendering import render
from apps.web.views.common import redirect
from packages.platform.auth.dependencies import get_current_user, get_db
from packages.platform.auth.models import CurrentUser

router = APIRouter(prefix="/approvals")


@router.get("", name="approvals_inbox")
async def inbox(request: Request, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)) -> Response:
    return render(request, "approvals/inbox.html", {"items": await import_flows.list_inbox(db, user)})


async def _render_detail(
    request: Request, db: AsyncSession, user: CurrentUser, approval_id: uuid.UUID, *, error: str | None = None,
    status_code: int = 200,
) -> Response:
    try:
        view = await import_flows.get_visible_approval(db, user, approval_id)
    except FlowError as exc:
        return render(request, "errors/404.html", {"message": exc.message}, status_code=404)
    return render(
        request,
        "approvals/detail.html",
        {"approval": view.approval, "run": view.run, "request_payload": view.approval.payload,
         "can_resolve": view.can_resolve, "error": error},
        status_code=status_code,
    )


@router.get("/{approval_id}", name="approval_detail")
async def detail(
    approval_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    return await _render_detail(request, db, user, approval_id)


@router.post("/{approval_id}")
async def resolve(
    approval_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    """
    Recibe el formulario de una opción. Los campos dependen del HITL, por eso se
    lee el formulario entero en vez de declarar parámetros.
    """
    form = await request.form()
    option_id = str(form.get("option_id", ""))
    view = None
    try:
        view = await import_flows.get_visible_approval(db, user, approval_id)
        option = next((o for o in view.approval.payload.get("options", []) if o.get("id") == option_id), None)
        schema = option.get("fields_schema") if option else None
        raw = {k: v for k, v in form.items() if isinstance(v, str) and k != "option_id"}
        files = {k: v for k, v in form.items() if isinstance(v, UploadFile)}
        run = await import_flows.resolve_approval(
            db, user=user, approval_id=approval_id, option_id=option_id,
            values=import_flows.coerce_form_values(schema, raw), files=files, ip=client_ip(request),
        )
    except FlowError as exc:
        return await _render_detail(request, db, user, approval_id, error=exc.message, status_code=exc.status_code)
    return redirect(request, f"/runs/{run.id}")
