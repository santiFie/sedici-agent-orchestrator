"""Cuenta del usuario: cambio de contraseña."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.api.deps import client_ip, set_session_cookie
from apps.web.rendering import render
from packages.platform.auth.dependencies import get_current_user, get_db
from packages.platform.auth.models import CurrentUser
from packages.platform.auth.passwords import MIN_PASSWORD_LENGTH

router = APIRouter(prefix="/account")


@router.get("/password")
async def password_page(request: Request, user: CurrentUser = Depends(get_current_user)) -> Response:
    return render(request, "account/password.html", {"min_length": MIN_PASSWORD_LENGTH})


@router.post("/password")
async def password_submit(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    context: dict = {"min_length": MIN_PASSWORD_LENGTH}
    if new_password != new_password_confirm:
        return render(request, "account/password.html", {**context, "error": "Las contraseñas nuevas no coinciden."}, status_code=400)
    try:
        token = await flows.change_password(
            db,
            user=user,
            current_password=current_password,
            new_password=new_password,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except flows.FlowError as exc:
        return render(request, "account/password.html", {**context, "error": exc.message}, status_code=exc.status_code)
    # Cambiar la contraseña revoca todas las sesiones; esta sigue con una nueva.
    response = render(request, "account/password.html", {**context, "success": True})
    set_session_cookie(response, token)
    return response
