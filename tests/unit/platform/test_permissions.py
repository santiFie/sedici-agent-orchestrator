"""Catálogo de permisos, roles de sistema y `require_permission`."""

import re

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from packages.platform.auth.dependencies import get_optional_user, require_permission
from packages.platform.approvals.models import KIND_PERMISSIONS, UNMAPPED_KIND_PERMISSION, required_permission
from packages.platform.rbac.permissions import HITL_PERMISSIONS, PERMISSIONS, SYSTEM_ROLES

pytestmark = pytest.mark.unit

CODE_PATTERN = re.compile(r"^(admin|runs|workflow|hitl|tool):[a-z_]+(\.[a-z_]+)*$")


def test_permission_codes_follow_the_taxonomy():
    for code in PERMISSIONS:
        assert CODE_PATTERN.match(code), code


def test_admin_role_has_every_permission_and_roles_only_use_known_codes():
    assert set(SYSTEM_ROLES["admin"][1]) == set(PERMISSIONS)
    for _, codes in SYSTEM_ROLES.values():
        assert set(codes) <= set(PERMISSIONS)


@pytest.fixture
def guarded_app() -> FastAPI:
    app = FastAPI()

    @app.get("/guarded")
    def guarded(user=Depends(require_permission("runs:view_all"))):
        return {"email": user.email}

    return app


def test_require_permission_without_session_returns_401(guarded_app):
    guarded_app.dependency_overrides[get_optional_user] = lambda: None
    assert TestClient(guarded_app).get("/guarded").status_code == 401


def test_require_permission_without_the_permission_returns_403(guarded_app, make_user):
    # Tener un rol llamado "admin" no alcanza: se chequean permisos, no nombres de rol.
    guarded_app.dependency_overrides[get_optional_user] = lambda: make_user("runs:diagnostic.run", roles=("admin",))
    assert TestClient(guarded_app).get("/guarded").status_code == 403


def test_require_permission_with_the_permission_passes(guarded_app, make_user):
    guarded_app.dependency_overrides[get_optional_user] = lambda: make_user("runs:view_all")
    assert TestClient(guarded_app).get("/guarded").status_code == 200


def test_hitl_catalog_after_the_error_contract():
    """Spec 015: `hitl:error_review` reemplaza a los permisos de los HITL que eliminó develop."""
    assert HITL_PERMISSIONS == ["hitl:validate_regex", "hitl:error_review", "hitl:approve_import"]
    assert "hitl:dedup_review" not in PERMISSIONS
    assert "hitl:dspace_target" not in PERMISSIONS
    for role in ("catalogador", "revisor"):
        assert set(HITL_PERMISSIONS) <= set(SYSTEM_ROLES[role][1]), role


def test_every_hitl_kind_maps_to_its_permission():
    assert KIND_PERMISSIONS == {
        "validate_regex": "hitl:validate_regex",
        "error_review": "hitl:error_review",
        "approve_import": "hitl:approve_import",
    }
    # Los kinds retirados ya no tienen permiso propio: quedan reservados a administradores
    for legacy in ("dedup_error_review", "dspace_target_review"):
        assert required_permission(legacy) == UNMAPPED_KIND_PERMISSION
