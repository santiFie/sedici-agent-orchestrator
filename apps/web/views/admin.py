"""Administración de usuarios: alta por invitación, roles, activación y auditoría."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.api.routes.admin import invite_url
from apps.web.rendering import render
from apps.web.views.common import redirect
from packages.platform.audit import service as audit
from packages.platform.auth import service as auth
from packages.platform.auth.dependencies import get_db, require_permission
from packages.platform.auth.models import CurrentUser
from packages.platform.rbac import service as rbac
from packages.platform.rbac.permissions import ADMIN_AUDIT_READ, ADMIN_USERS_MANAGE

router = APIRouter(prefix="/admin")

require_admin = require_permission(ADMIN_USERS_MANAGE)


async def _users_page(
    request: Request,
    db: AsyncSession,
    *,
    error: str | None = None,
    invite: dict | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "admin/users.html",
        {
            "users": await auth.list_users(db),
            "roles": await rbac.list_roles(db),
            "error": error,
            "invite": invite,
        },
        status_code=status_code,
    )


@router.get("/users", name="admin_users")
async def users_page(request: Request, db: AsyncSession = Depends(get_db), _: CurrentUser = Depends(require_admin)) -> Response:
    return await _users_page(request, db)


@router.post("/users")
async def create_user(
    request: Request,
    email: str = Form(...),
    full_name: str = Form(...),
    role_ids: list[uuid.UUID] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    actor: CurrentUser = Depends(require_admin),
) -> Response:
    try:
        result = await flows.create_user_with_invite(db, actor=actor, email=email, full_name=full_name, role_ids=role_ids)
    except flows.FlowError as exc:
        return await _users_page(request, db, error=exc.message, status_code=exc.status_code)
    invite = {"email": result.user.email, "url": invite_url(request, result.invite_token)}
    return await _users_page(request, db, invite=invite, status_code=201)


@router.post("/users/{user_id}/invite")
async def reinvite(
    user_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), actor: CurrentUser = Depends(require_admin)
) -> Response:
    try:
        result = await flows.reinvite(db, actor=actor, user_id=user_id)
    except flows.FlowError as exc:
        return await _users_page(request, db, error=exc.message, status_code=exc.status_code)
    return await _users_page(request, db, invite={"email": result.user.email, "url": invite_url(request, result.invite_token)})


@router.post("/users/{user_id}/roles")
async def set_roles(
    user_id: uuid.UUID,
    request: Request,
    role_ids: list[uuid.UUID] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    actor: CurrentUser = Depends(require_admin),
) -> Response:
    try:
        await flows.set_user_roles(db, actor=actor, user_id=user_id, role_ids=role_ids)
    except flows.FlowError as exc:
        return await _users_page(request, db, error=exc.message, status_code=exc.status_code)
    return redirect(request, "/admin/users")


@router.post("/users/{user_id}/deactivate")
async def deactivate(
    user_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), actor: CurrentUser = Depends(require_admin)
) -> Response:
    try:
        await flows.set_user_active(db, actor=actor, user_id=user_id, active=False)
    except flows.FlowError as exc:
        return await _users_page(request, db, error=exc.message, status_code=exc.status_code)
    return redirect(request, "/admin/users")


@router.post("/users/{user_id}/activate")
async def activate(
    user_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), actor: CurrentUser = Depends(require_admin)
) -> Response:
    try:
        await flows.set_user_active(db, actor=actor, user_id=user_id, active=True)
    except flows.FlowError as exc:
        return await _users_page(request, db, error=exc.message, status_code=exc.status_code)
    return redirect(request, "/admin/users")


@router.get("/audit", name="admin_audit")
async def audit_page(
    request: Request, db: AsyncSession = Depends(get_db), _: CurrentUser = Depends(require_permission(ADMIN_AUDIT_READ))
) -> Response:
    users_by_id = {u.id: u.email for u in await auth.list_users(db)}
    return render(request, "admin/audit.html", {"events": await audit.list_recent(db), "users_by_id": users_by_id})
