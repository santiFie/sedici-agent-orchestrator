"""
Páginas Jinja y manejo de errores HTML vs. JSON, sin base de datos.

Solo se prueban vistas que no consultan la base; las que sí lo hacen se
cubren en tests/integration/platform.
"""

import pytest

from apps.web.views.common import safe_next
from packages.platform.rbac.permissions import ADMIN_USERS_MANAGE

pytestmark = pytest.mark.unit

HTML = {"Accept": "text/html"}


def test_login_page_renders(client):
    response = client.get("/login?next=/runs", headers=HTML)
    assert response.status_code == 200
    assert 'name="next" value="/runs"' in response.text
    assert "htmx-2.0.11.min.js" in response.text


def test_login_page_redirects_when_already_logged_in(client, login_as, make_user):
    login_as(make_user())
    response = client.get("/login?next=/runs", headers=HTML)
    assert response.status_code == 303
    assert response.headers["location"] == "/runs"


def test_protected_page_redirects_to_login(client):
    response = client.get("/runs", headers=HTML)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/runs"


def test_protected_page_with_htmx_uses_hx_redirect(client):
    response = client.get("/runs", headers={**HTML, "HX-Request": "true"})
    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == "/login?next=/runs"


def test_api_returns_json_401(client):
    response = client.get("/api/auth/me", headers=HTML)
    assert response.status_code == 401
    assert response.json() == {"detail": "No autenticado"}


def test_page_without_permission_renders_403(client, login_as, make_user):
    login_as(make_user())
    response = client.get("/admin/users", headers=HTML)
    assert response.status_code == 403
    assert "No tenés permiso" in response.text


def test_unknown_page_renders_404(client, login_as, make_user):
    login_as(make_user())
    response = client.get("/no-existe", headers=HTML)
    assert response.status_code == 404
    assert "No encontramos" in response.text


def test_navigation_shows_only_allowed_sections(client, login_as, make_user):
    login_as(make_user())
    page = client.get("/account/password", headers=HTML).text
    assert 'href="/admin/users"' not in page

    login_as(make_user(ADMIN_USERS_MANAGE))
    page = client.get("/account/password", headers=HTML).text
    assert 'href="/admin/users"' in page


def test_api_me_returns_permissions(client, login_as, make_user):
    login_as(make_user("runs:view_all", roles=("revisor",)))
    body = client.get("/api/auth/me").json()
    assert body["roles"] == ["revisor"]
    assert body["permissions"] == ["runs:view_all"]


def test_static_vendor_files_are_served(client):
    assert client.get("/static/vendor/htmx-2.0.11.min.js").status_code == 200
    assert client.get("/static/vendor/htmx-ext-sse-2.2.4.js").status_code == 200


@pytest.mark.parametrize(
    "value, expected",
    [
        ("/runs", "/runs"),
        ("/runs?x=1", "/runs?x=1"),
        ("//evil.test", "/"),
        ("https://evil.test", "/"),
        ("/\\evil.test", "/"),
        (None, "/"),
        ("", "/"),
    ],
)
def test_safe_next_only_allows_local_paths(value, expected):
    assert safe_next(value) == expected


# ---------------------------------------------------------------------------
# Bitácora del run: eventos de recuperación y errores estructurados (spec 015)
# ---------------------------------------------------------------------------

def _run_event(event_type: str, payload: dict) -> str:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from apps.web.rendering import render_fragment

    event = SimpleNamespace(id=1, type=event_type, payload=payload, created_at=datetime(2026, 12, 21, tzinfo=timezone.utc))
    return render_fragment("partials/run_event.html", event=event)


def test_run_log_renders_recovery_events_with_labels():
    html = _run_event("recovery", {
        "node": "PDFIngest", "phase": "Ingesta", "level": 0, "outcome": "quarantined", "code": None,
        "count": 12, "attempts": 3, "duration_s": None, "message": "PDFIngest · Reintento automático · a cuarentena",
    })
    text = " ".join(html.split())  # la plantilla parte la línea; se compara el texto normalizado
    assert "Reintento automático</strong> · PDFIngest:" in text
    assert "12 a cuarentena <code>sin código</code>" in text  # la cantidad va pegada al resultado
    assert "(3 intentos)" in text and "recuperado en" not in text

    single = " ".join(_run_event("recovery", {
        "node": "ValidateDspaceTarget", "phase": "Exportación", "level": 2, "outcome": "resolved",
        "code": "DSPACE_COLLECTION_NOT_FOUND", "count": 1, "attempts": None, "duration_s": 18.46, "message": "x",
    }).split())
    assert "ValidateDspaceTarget: resuelto <code>DSPACE_COLLECTION_NOT_FOUND</code>" in single  # sin cantidad si es 1
    assert "(recuperado en 18.5 s)" in single and "intentos" not in single


def test_run_log_renders_structured_and_legacy_node_errors():
    html = _run_event("progress", {
        "message": "Crosswalk y deduplicación · Deduplicate", "duration_ms": 1500,
        "node_error": {"code": "DEDUP_DATA_REJECTED", "category": "human_recoverable", "message": "CSV rechazado"},
    })
    assert "DEDUP_DATA_REJECTED" in html and "CSV rechazado" in html and "human_recoverable" in html
    assert "{" not in html.split("text-error", 1)[1]  # no vuelca el dict
    legacy = _run_event("progress", {"message": "x", "duration_ms": None, "node_error": "code='X' message='viejo'"})
    assert "viejo" in legacy
