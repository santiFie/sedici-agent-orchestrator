"""
Dependencias de FastAPI para autenticación y autorización.

Uso en un endpoint:

    @router.post("/runs/diagnostic")
    async def launch(user: CurrentUser = Depends(require_permission(RUNS_DIAGNOSTIC_RUN))):
        ...

- Sin sesión válida → 401 (la api lo traduce a JSON en `/api/*` y a una
  redirección a `/login` en las páginas HTML).
- Sesión válida sin el permiso → 403.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.auth.models import CurrentUser
from packages.platform.auth.service import resolve_session
from packages.platform.config import get_settings
from packages.platform.db.session import get_session_factory


async def get_db() -> AsyncIterator[AsyncSession]:
    """Sesión de base por request. Los endpoints hacen `commit()` explícito."""
    async with get_session_factory()() as session:
        yield session


async def get_optional_user(request: Request, db: AsyncSession = Depends(get_db)) -> CurrentUser | None:
    """Usuario de la sesión, o None. Se cachea en `request.state` para no resolverlo dos veces."""
    if hasattr(request.state, "current_user"):
        return request.state.current_user
    token = request.cookies.get(get_settings().session_cookie_name)
    user = await resolve_session(db, token) if token else None
    request.state.current_user = user
    return user


async def get_current_user(user: CurrentUser | None = Depends(get_optional_user)) -> CurrentUser:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No autenticado")
    return user


def require_permission(code: str) -> Callable[..., Coroutine[Any, Any, CurrentUser]]:
    """Fábrica de dependencias: exige un permiso atómico (nunca un nombre de rol)."""

    async def dependency(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not user.has_permission(code):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Falta el permiso {code}")
        return user

    return dependency
