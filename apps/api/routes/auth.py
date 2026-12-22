"""Endpoints JSON de autenticación: login, logout y usuario actual."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.api.deps import clear_session_cookie, client_ip, set_session_cookie
from packages.platform.auth.dependencies import get_current_user, get_db, get_optional_user
from packages.platform.auth.models import CurrentUser
from packages.platform.config import get_settings

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginIn(BaseModel):
    email: str
    password: str


class MeOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    roles: list[str]
    permissions: list[str]

    @classmethod
    def from_user(cls, user: CurrentUser) -> MeOut:
        return cls(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            roles=sorted(user.roles),
            permissions=sorted(user.permissions),
        )


@router.post("/login", response_model=MeOut)
async def login(body: LoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db)) -> MeOut:
    try:
        result = await flows.login(
            db,
            email=body.email,
            password=body.password,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except flows.FlowError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    set_session_cookie(response, result.session_token)
    me = await flows.auth.load_current_user(db, result.user.id)
    assert me is not None
    return MeOut.from_user(me)


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser | None = Depends(get_optional_user),
) -> Response:
    await flows.logout(
        db, token=request.cookies.get(get_settings().session_cookie_name), user=user, ip=client_ip(request)
    )
    response.status_code = 204
    clear_session_cookie(response)
    return response


@router.get("/me", response_model=MeOut)
async def me(user: CurrentUser = Depends(get_current_user)) -> MeOut:
    """Usuario actual y sus permisos (la UI los usa solo para mostrar u ocultar opciones)."""
    return MeOut.from_user(user)
