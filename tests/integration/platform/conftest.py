"""
Fixtures de integración de la plataforma.

Requieren el stack levantado (`make platform-up`) y el admin de desarrollo
creado (`make platform-create-admin-dev`). Hablan con la api real por HTTP;
si no responde, todos los tests se marcan como `skipped`.

Variables (por defecto se toman de `.env.example`):
- APP_TEST_BASE_URL       (http://localhost:8010)
- APP_DEV_ADMIN_EMAIL / APP_DEV_ADMIN_PASSWORD
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]


def _example_env() -> dict[str, str]:
    values: dict[str, str] = {}
    example = ROOT / ".env.example"
    if example.exists():
        for line in example.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def _setting(name: str, default: str = "") -> str:
    return os.environ.get(name) or _example_env().get(name, default)


BASE_URL = _setting("APP_TEST_BASE_URL", "http://localhost:8010")
ORIGIN = _setting("APP_ALLOWED_ORIGIN", "http://localhost:8010")


def new_client() -> httpx.Client:
    """Cliente con su propio jar de cookies (una "pestaña" de navegador)."""
    return httpx.Client(base_url=BASE_URL, headers={"Origin": ORIGIN}, timeout=30)


@pytest.fixture(name="new_client")
def new_client_fixture():
    """Fábrica de clientes HTTP independientes (cada uno con sus cookies)."""
    clients: list[httpx.Client] = []

    def _new() -> httpx.Client:
        client = new_client()
        clients.append(client)
        return client

    yield _new
    for client in clients:
        client.close()


@pytest.fixture
def base_url() -> str:
    return BASE_URL


@pytest.fixture(scope="session", autouse=True)
def _require_running_stack() -> None:
    try:
        httpx.get(f"{BASE_URL}/api/health", timeout=3).raise_for_status()
    except httpx.HTTPError:
        pytest.skip(f"La plataforma no responde en {BASE_URL} (corré `make platform-up`)", allow_module_level=True)


@pytest.fixture
def admin() -> Iterator[httpx.Client]:
    client = new_client()
    response = client.post(
        "/api/auth/login",
        json={"email": _setting("APP_DEV_ADMIN_EMAIL"), "password": _setting("APP_DEV_ADMIN_PASSWORD")},
    )
    if response.status_code != 200:
        pytest.skip("No se pudo iniciar sesión como admin de desarrollo (`make platform-create-admin-dev`)")
    yield client
    client.close()


@pytest.fixture
def invite_user(admin: httpx.Client):
    """Crea un usuario con los roles pedidos, completa su invitación y devuelve (cliente logueado, email, password)."""
    created: list[httpx.Client] = []

    def _invite(*role_names: str) -> tuple[httpx.Client, str, str]:
        roles = {r["name"]: r["id"] for r in admin.get("/api/admin/roles").json()}
        email = f"it-{uuid.uuid4().hex[:10]}@sedici.test"
        response = admin.post(
            "/api/admin/users",
            json={"email": email, "full_name": "Usuario de Integración", "role_ids": [roles[n] for n in role_names]},
        )
        assert response.status_code == 201, response.text
        token = response.json()["set_password_url"].split("token=", 1)[1]
        password = f"pw-{uuid.uuid4().hex}"

        client = new_client()
        created.append(client)
        done = client.post(
            "/set-password", data={"token": token, "password": password, "password_confirm": password}
        )
        assert done.status_code == 303, done.text
        assert client.post("/api/auth/login", json={"email": email, "password": password}).status_code == 200
        return client, email, password

    yield _invite
    for client in created:
        client.close()
