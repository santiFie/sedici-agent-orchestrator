"""
Fixtures de la suite unitaria de la plataforma.

Ningún test abre conexiones: la app se crea sin ejecutar su `lifespan`
(TestClient sin `with`), y las dependencias de sesión y usuario se
reemplazan con `app.dependency_overrides`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from packages.platform.auth.dependencies import get_db, get_optional_user
from packages.platform.auth.models import CurrentUser
from packages.platform.config import get_settings

ORIGIN = get_settings().allowed_origin


def _make_user(*permissions: str, roles: tuple[str, ...] = ()) -> CurrentUser:
    return CurrentUser(
        id=uuid.uuid4(),
        email="persona@sedici.test",
        full_name="Persona de Prueba",
        roles=frozenset(roles),
        permissions=frozenset(permissions),
    )


def _session_of(user: CurrentUser | None) -> Callable[[Request], CurrentUser | None]:
    """
    Reemplazo de `get_optional_user`. Igual que la dependencia real, deja el
    usuario en `request.state` (de ahí lo toman los templates).
    """

    def dependency(request: Request) -> CurrentUser | None:
        request.state.current_user = user
        return user

    return dependency


class _NoDatabase:
    """Sesión falsa: falla si una vista intenta usar la base en un test unitario."""

    def __getattr__(self, name: str):
        raise AssertionError(f"El test unitario intentó usar la base de datos (session.{name})")


@pytest.fixture
def app() -> Iterator[FastAPI]:
    from apps.api.main import create_app

    application = create_app()

    async def no_db():
        yield _NoDatabase()

    application.dependency_overrides[get_db] = no_db
    application.dependency_overrides[get_optional_user] = _session_of(None)
    yield application
    application.dependency_overrides.clear()


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    # Sin `with`: no se ejecuta el lifespan (no se abre el pool de Procrastinate).
    return TestClient(app, headers={"Origin": ORIGIN}, follow_redirects=False)


@pytest.fixture
def make_user() -> Callable[..., CurrentUser]:
    """Crea un `CurrentUser` con los permisos (y roles) indicados."""
    return _make_user


@pytest.fixture
def login_as(app: FastAPI) -> Callable[[CurrentUser | None], None]:
    """Simula la sesión de un usuario (o ninguna) en la app del test."""

    def _login_as(user: CurrentUser | None) -> None:
        app.dependency_overrides[get_optional_user] = _session_of(user)

    return _login_as
