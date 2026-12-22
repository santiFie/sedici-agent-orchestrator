"""
Estructura de las migraciones que tocan los permisos de los HITL (spec 015).

Se analizan con `ast`, sin importarlas ni conectarse a la base: lo que se verifica
es que una migración aplicada no dependa del catálogo vivo. Si importara
`HITL_PERMISSIONS`, al cambiar el catálogo su downgrade borraría códigos distintos
de los que creó. El comportamiento contra PostgreSQL se prueba en los tests de
integración (solo si se piden).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

VERSIONS = Path(__file__).resolve().parents[3] / "packages/platform/db/migrations/versions"
CATALOG_MODULE = "packages.platform.rbac.permissions"


def _module(prefix: str) -> ast.Module:
    (path,) = VERSIONS.glob(f"{prefix}_*.py")
    return ast.parse(path.read_text(encoding="utf-8"))


def _assigned(tree: ast.Module, name: str):
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                return ast.literal_eval(node.value)
    raise AssertionError(f"La migración no define {name}")


def _imported_modules(tree: ast.Module) -> set[str]:
    return {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def test_0006_follows_0005():
    assert _assigned(_module("0005"), "revision") == "0005"
    assert _assigned(_module("0006"), "revision") == "0006"
    assert _assigned(_module("0006"), "down_revision") == "0005"


@pytest.mark.parametrize("prefix", ["0005", "0006"])
def test_hitl_migrations_do_not_depend_on_the_live_catalog(prefix):
    assert CATALOG_MODULE not in _imported_modules(_module(prefix))


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def test_0005_downgrade_removes_exactly_what_it_created():
    tree = _module("0005")
    assert set(_assigned(tree, "CREATED_PERMISSIONS")) == {
        "workflow:bulk_import.run",
        "hitl:validate_regex",
        "hitl:dedup_review",
        "hitl:dspace_target",
        "hitl:approve_import",
    }
    assert "CREATED_PERMISSIONS" in _names(_function(tree, "downgrade"))


def test_0006_names_the_permissions_and_legacy_kinds_literally():
    tree = _module("0006")
    assert _assigned(tree, "NEW_PERMISSION") == "hitl:error_review"
    assert set(_assigned(tree, "LEGACY_PERMISSIONS")) == {"hitl:dedup_review", "hitl:dspace_target"}
    assert set(_assigned(tree, "LEGACY_KINDS")) == {"dedup_error_review", "dspace_target_review"}
