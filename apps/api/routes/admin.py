"""Endpoints JSON de administración de usuarios y roles."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from packages.platform.auth import service as auth
from packages.platform.auth.dependencies import get_db, require_permission
from packages.platform.auth.models import CurrentUser
from packages.platform.db.models import User
from packages.platform.rbac import service as rbac
from packages.platform.rbac.permissions import ADMIN_USERS_MANAGE

router = APIRouter(prefix="/admin", tags=["admin"])

require_admin = require_permission(ADMIN_USERS_MANAGE)


class RoleOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    is_system: bool
    permissions: list[str]


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    is_active: bool
    roles: list[str]

    @classmethod
    def from_user(cls, user: User) -> UserOut:
        return cls(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            is_active=user.is_active,
            roles=sorted(r.name for r in user.roles),
        )


class CreateUserIn(BaseModel):
    email: str
    full_name: str
    role_ids: list[uuid.UUID] = []


class InviteOut(BaseModel):
    user: UserOut
    # Link de un solo uso para que el usuario defina su contraseña. No hay SMTP:
    # el admin lo entrega por un canal interno.
    set_password_url: str


class RolesIn(BaseModel):
    role_ids: list[uuid.UUID]


def invite_url(request: Request, token: str) -> str:
    return str(request.url_for("set_password_page").include_query_params(token=token))


def _http_error(exc: flows.FlowError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(db: AsyncSession = Depends(get_db), _: CurrentUser = Depends(require_admin)) -> list[RoleOut]:
    return [
        RoleOut(
            id=r.id,
            name=r.name,
            description=r.description,
            is_system=r.is_system,
            permissions=sorted(p.code for p in r.permissions),
        )
        for r in await rbac.list_roles(db)
    ]


@router.get("/users", response_model=list[UserOut])
async def list_users(db: AsyncSession = Depends(get_db), _: CurrentUser = Depends(require_admin)) -> list[UserOut]:
    return [UserOut.from_user(u) for u in await auth.list_users(db)]


@router.post("/users", response_model=InviteOut, status_code=201)
async def create_user(
    body: CreateUserIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: CurrentUser = Depends(require_admin),
) -> InviteOut:
    try:
        result = await flows.create_user_with_invite(
            db, actor=actor, email=body.email, full_name=body.full_name, role_ids=body.role_ids
        )
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return InviteOut(user=UserOut.from_user(result.user), set_password_url=invite_url(request, result.invite_token))


@router.post("/users/{user_id}/invite", response_model=InviteOut)
async def reinvite(
    user_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: CurrentUser = Depends(require_admin),
) -> InviteOut:
    try:
        result = await flows.reinvite(db, actor=actor, user_id=user_id)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return InviteOut(user=UserOut.from_user(result.user), set_password_url=invite_url(request, result.invite_token))


@router.post("/users/{user_id}/roles", response_model=UserOut)
async def set_roles(
    user_id: uuid.UUID,
    body: RolesIn,
    db: AsyncSession = Depends(get_db),
    actor: CurrentUser = Depends(require_admin),
) -> UserOut:
    try:
        user = await flows.set_user_roles(db, actor=actor, user_id=user_id, role_ids=body.role_ids)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return UserOut.from_user(user)


@router.post("/users/{user_id}/deactivate", response_model=UserOut)
async def deactivate(
    user_id: uuid.UUID, db: AsyncSession = Depends(get_db), actor: CurrentUser = Depends(require_admin)
) -> UserOut:
    try:
        user = await flows.set_user_active(db, actor=actor, user_id=user_id, active=False)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return UserOut.from_user(user)


@router.post("/users/{user_id}/activate", response_model=UserOut)
async def activate(
    user_id: uuid.UUID, db: AsyncSession = Depends(get_db), actor: CurrentUser = Depends(require_admin)
) -> UserOut:
    try:
        user = await flows.set_user_active(db, actor=actor, user_id=user_id, active=True)
    except flows.FlowError as exc:
        raise _http_error(exc) from exc
    return UserOut.from_user(user)
