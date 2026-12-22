"""Login, logout y definición de contraseña desde un link de invitación."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import flows
from apps.api.deps import clear_session_cookie, client_ip, set_session_cookie
from apps.web.rendering import render
from apps.web.views.common import redirect, safe_next
from packages.platform.auth import service as auth
from packages.platform.auth.dependencies import get_db, get_optional_user
from packages.platform.auth.models import CurrentUser
from packages.platform.auth.passwords import MIN_PASSWORD_LENGTH
from packages.platform.config import get_settings

router = APIRouter()

NOTICES = {
    "password_set": "Contraseña guardada. Ya podés iniciar sesión.",
    "logged_out": "Cerraste la sesión.",
}


@router.get("/login", name="login_page")
async def login_page(
    request: Request,
    next: str | None = None,
    notice: str | None = None,
    user: CurrentUser | None = Depends(get_optional_user),
) -> Response:
    if user is not None:
        return redirect(request, safe_next(next))
    return render(request, "auth/login.html", {"next": safe_next(next), "notice": NOTICES.get(notice or "")})


@router.post("/login")
async def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        result = await flows.login(
            db, email=email, password=password, ip=client_ip(request), user_agent=request.headers.get("user-agent")
        )
    except flows.FlowError as exc:
        return render(
            request,
            "auth/login.html",
            {"next": safe_next(next), "email": email, "error": exc.message},
            status_code=exc.status_code,
        )
    response = redirect(request, safe_next(next))
    set_session_cookie(response, result.session_token)
    return response


@router.post("/logout")
async def logout(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser | None = Depends(get_optional_user),
) -> Response:
    await flows.logout(
        db, token=request.cookies.get(get_settings().session_cookie_name), user=user, ip=client_ip(request)
    )
    response = redirect(request, "/login?notice=logged_out")
    clear_session_cookie(response)
    return response


@router.get("/set-password", name="set_password_page")
async def set_password_page(request: Request, token: str = "", db: AsyncSession = Depends(get_db)) -> Response:
    action_token = await auth.peek_action_token(db, token, (auth.PURPOSE_INVITE, auth.PURPOSE_PASSWORD_RESET))
    return render(
        request,
        "auth/set_password.html",
        {"token": token, "valid": action_token is not None, "min_length": MIN_PASSWORD_LENGTH},
        status_code=200 if action_token else 400,
    )


@router.post("/set-password")
async def set_password_submit(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> Response:
    context = {"token": token, "valid": True, "min_length": MIN_PASSWORD_LENGTH}
    if password != password_confirm:
        return render(request, "auth/set_password.html", {**context, "error": "Las contraseñas no coinciden."}, status_code=400)
    try:
        await flows.complete_invite(db, token=token, password=password, ip=client_ip(request))
    except flows.FlowError as exc:
        return render(request, "auth/set_password.html", {**context, "error": exc.message}, status_code=exc.status_code)
    return redirect(request, "/login?notice=password_set")
