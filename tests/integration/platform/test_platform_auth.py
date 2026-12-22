"""Login, sesiones, invitaciones y permisos contra la plataforma real."""

import uuid

import httpx
import pytest

pytestmark = pytest.mark.integration


def test_mutating_request_without_origin_is_rejected(base_url):
    response = httpx.post(f"{base_url}/api/auth/login", json={"email": "x", "password": "y"})
    assert response.status_code == 403


def test_bad_credentials_get_a_generic_message(new_client):
    unknown = new_client().post("/api/auth/login", json={"email": f"{uuid.uuid4().hex}@x.test", "password": "x" * 12})
    assert unknown.status_code == 401
    assert unknown.json()["detail"] == "Credenciales inválidas."


def test_admin_session_and_logout_revokes_cookie(admin, new_client):
    me = admin.get("/api/auth/me").json()
    assert "admin:users.manage" in me["permissions"]

    cookie = admin.cookies.get("session_id")
    assert admin.post("/api/auth/logout").status_code == 204
    stale = new_client()
    stale.cookies.set("session_id", cookie)
    assert stale.get("/api/auth/me").status_code == 401


def test_invite_token_is_single_use(admin, new_client):
    roles = {r["name"]: r["id"] for r in admin.get("/api/admin/roles").json()}
    response = admin.post(
        "/api/admin/users",
        json={"email": f"it-{uuid.uuid4().hex[:10]}@sedici.test", "full_name": "Uno", "role_ids": [roles["revisor"]]},
    )
    token = response.json()["set_password_url"].split("token=", 1)[1]
    form = {"token": token, "password": "una-clave-larga", "password_confirm": "una-clave-larga"}
    client = new_client()
    assert client.post("/set-password", data=form).status_code == 303
    assert client.post("/set-password", data=form).status_code == 400


def test_catalogador_cannot_administer(invite_user):
    client, _, _ = invite_user("catalogador")
    assert client.get("/api/admin/users").status_code == 403
    assert client.get("/admin/users", headers={"Accept": "text/html"}).status_code == 403


def test_deactivating_a_user_revokes_their_sessions(admin, invite_user):
    client, email, password = invite_user("catalogador")
    user_id = next(u["id"] for u in admin.get("/api/admin/users").json() if u["email"] == email)

    assert admin.post(f"/api/admin/users/{user_id}/deactivate").status_code == 200
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", json={"email": email, "password": password}).status_code == 401


def test_admin_cannot_remove_own_user_management(admin):
    me = admin.get("/api/auth/me").json()
    response = admin.post(f"/api/admin/users/{me['id']}/roles", json={"role_ids": []})
    assert response.status_code == 400
