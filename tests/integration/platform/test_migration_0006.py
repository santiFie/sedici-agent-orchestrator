"""
Migración 0006 (spec 015) contra PostgreSQL real, en una base temporal.

No toca la base de desarrollo: crea `platform_mig_<id>` en el mismo servidor, aplica
las migraciones con Alembic en un subproceso (con `APP_DATABASE_URL` apuntando a esa
base), arma un escenario en la revisión 0005, sube a 0006, baja y vuelve a subir.
Al final la base se borra.

Requiere el Postgres de `docker-compose.platform.yml` (puerto 5433).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
SERVER = os.environ.get("APP_TEST_PG_SERVER", "platform:platform@localhost:5433")
ADMIN_DSN = f"postgresql://{SERVER}/platform"

LEGACY = ("hitl:dedup_review", "hitl:dspace_target")
NEW = "hitl:error_review"


@pytest.fixture
def scratch_db() -> Iterator[str]:
    name = f"platform_mig_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=3)
    except psycopg.Error:
        pytest.skip("PostgreSQL de la plataforma no disponible en el puerto 5433")
    with admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            yield name
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _alembic(db: str, *args: str) -> None:
    env = {**os.environ, "APP_DATABASE_URL": f"postgresql+psycopg://{SERVER}/{db}"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


def _connect(db: str) -> psycopg.Connection:
    return psycopg.connect(f"postgresql://{SERVER}/{db}", autocommit=True)


def _role_codes(conn: psycopg.Connection, role: str) -> set[str]:
    rows = conn.execute(
        "SELECT p.code FROM app.role_permissions rp JOIN app.roles r ON r.id = rp.role_id "
        "JOIN app.permissions p ON p.id = rp.permission_id WHERE r.name = %s",
        (role,),
    ).fetchall()
    return {code for (code,) in rows}


def _codes(conn: psycopg.Connection) -> set[str]:
    return {code for (code,) in conn.execute("SELECT code FROM app.permissions").fetchall()}


def _seed_scenario(conn: psycopg.Connection) -> dict[str, uuid.UUID]:
    """Escenario en la 0005: roles editados a mano y runs en pausa con HITL viejos y vigentes."""
    ids = {key: uuid.uuid4() for key in ("user", "curator", "legacy_run", "kept_run", "done_run", "review_run")}
    conn.execute("INSERT INTO app.users (id, email, full_name) VALUES (%s, %s, 'Test 0006')",
                 (ids["user"], f"mig-{ids['user'].hex[:6]}@test.local"))
    # Rol no de sistema con uno solo de los permisos viejos
    conn.execute("INSERT INTO app.roles (id, name, description) VALUES (%s, 'curador_dedup', '')", (ids["curator"],))
    conn.execute(
        "INSERT INTO app.role_permissions (role_id, permission_id) "
        "SELECT %s, id FROM app.permissions WHERE code = 'hitl:dedup_review'",
        (ids["curator"],),
    )
    conn.execute("INSERT INTO app.roles (id, name, description) VALUES (gen_random_uuid(), 'sin_hitl', '')")

    def run(run_id: uuid.UUID, status: str) -> None:
        conn.execute(
            "INSERT INTO app.runs (id, kind, status, created_by, input) VALUES (%s, 'bulk_import', %s, %s, '{}')",
            (run_id, status, ids["user"]),
        )

    def request(run_id: uuid.UUID, kind: str, status: str, permission: str) -> None:
        conn.execute(
            "INSERT INTO app.approval_requests (id, run_id, interrupt_id, kind, node, title, payload, "
            "required_permission, status) VALUES (gen_random_uuid(), %s, %s, %s, 'N', 'T', '{}', %s, %s)",
            (run_id, uuid.uuid4().hex, kind, permission, status),
        )

    # En pausa en un HITL retirado, con otra solicitud pendiente en el mismo run
    run(ids["legacy_run"], "waiting_approval")
    request(ids["legacy_run"], "dedup_error_review", "pending", "hitl:dedup_review")
    request(ids["legacy_run"], "approve_import", "pending", "hitl:approve_import")
    # En pausa en un HITL vigente: no se toca
    run(ids["kept_run"], "waiting_approval")
    request(ids["kept_run"], "approve_import", "pending", "hitl:approve_import")
    # Historia: una solicitud vieja ya resuelta conserva su permiso
    run(ids["done_run"], "succeeded")
    request(ids["done_run"], "dspace_target_review", "resolved", "hitl:dspace_target")
    # `error_review` creada antes de la 0006, con el permiso de respaldo: la pendiente se
    # corrige, la resuelta conserva el que tenía
    run(ids["review_run"], "waiting_approval")
    request(ids["review_run"], "error_review", "pending", "admin:roles.manage")
    request(ids["review_run"], "error_review", "resolved", "admin:roles.manage")
    return ids


def test_0006_upgrade_downgrade_and_upgrade_again(scratch_db):
    _alembic(scratch_db, "upgrade", "0005")
    with _connect(scratch_db) as conn:
        # La 0005 siembra el catálogo vigente (instalación nueva): simula una base vieja
        for code, description in (("hitl:dedup_review", "x"), ("hitl:dspace_target", "y")):
            conn.execute("INSERT INTO app.permissions (id, code, description) VALUES (gen_random_uuid(), %s, %s) "
                         "ON CONFLICT DO NOTHING", (code, description))
        conn.execute("DELETE FROM app.permissions WHERE code = %s", (NEW,))
        for role in ("catalogador", "revisor"):
            for code in LEGACY:
                conn.execute(
                    "INSERT INTO app.role_permissions (role_id, permission_id) SELECT r.id, p.id "
                    "FROM app.roles r, app.permissions p WHERE r.name = %s AND p.code = %s ON CONFLICT DO NOTHING",
                    (role, code),
                )
        ids = _seed_scenario(conn)

    # --- upgrade -------------------------------------------------------------
    _alembic(scratch_db, "upgrade", "0006")
    with _connect(scratch_db) as conn:
        codes = _codes(conn)
        assert NEW in codes and not codes & set(LEGACY)
        for role in ("admin", "catalogador", "revisor", "curador_dedup"):
            assert NEW in _role_codes(conn, role), role
        assert NEW not in _role_codes(conn, "sin_hitl")

        status, resumable, error, finished = conn.execute(
            "SELECT status, resumable, error, finished_at FROM app.runs WHERE id = %s", (ids["legacy_run"],),
        ).fetchone()
        assert (status, resumable) == ("failed", False) and finished is not None and "lanzala de nuevo" in error
        assert {s for (s,) in conn.execute(
            "SELECT status FROM app.approval_requests WHERE run_id = %s", (ids["legacy_run"],))} == {"cancelled"}
        events = conn.execute(
            "SELECT type, payload FROM app.run_events WHERE run_id = %s ORDER BY id", (ids["legacy_run"],),
        ).fetchall()
        assert [t for t, _ in events] == ["error", "status"] and events[1][1] == {"status": "failed"}
        audit = conn.execute(
            "SELECT actor_id, data FROM app.audit_events WHERE action = 'imports.closed_by_migration' AND target = %s",
            (str(ids["legacy_run"]),),
        ).fetchall()
        assert audit == [(None, {"migration": "0006", "kinds": ["dedup_error_review"]})]

        assert conn.execute("SELECT status FROM app.runs WHERE id = %s", (ids["kept_run"],)).fetchone()[0] == "waiting_approval"
        assert conn.execute("SELECT status FROM app.approval_requests WHERE run_id = %s",
                            (ids["kept_run"],)).fetchone()[0] == "pending"
        assert conn.execute("SELECT required_permission FROM app.approval_requests WHERE run_id = %s",
                            (ids["done_run"],)).fetchone()[0] == "hitl:dspace_target"
        assert dict(conn.execute(
            "SELECT status, required_permission FROM app.approval_requests WHERE run_id = %s", (ids["review_run"],),
        ).fetchall()) == {"pending": NEW, "resolved": "admin:roles.manage"}
        assert conn.execute("SELECT status FROM app.runs WHERE id = %s", (ids["review_run"],)).fetchone()[0] == "waiting_approval"

        # Una revisión de error pendiente creada después de la migración, para el downgrade
        conn.execute(
            "INSERT INTO app.approval_requests (id, run_id, interrupt_id, kind, node, title, payload, "
            "required_permission, status) VALUES (gen_random_uuid(), %s, 'later', 'error_review', 'N', 'T', "
            "%s, %s, 'pending')",
            (ids["kept_run"], json.dumps({}), NEW),
        )

    # --- downgrade -----------------------------------------------------------
    _alembic(scratch_db, "downgrade", "0005")
    with _connect(scratch_db) as conn:
        codes = _codes(conn)
        assert set(LEGACY) <= codes and NEW not in codes
        for role in ("admin", "catalogador", "revisor", "curador_dedup"):
            assert set(LEGACY) <= _role_codes(conn, role), role
        assert conn.execute(
            "SELECT required_permission FROM app.approval_requests WHERE interrupt_id = 'later'",
        ).fetchone()[0] == "admin:roles.manage"
        # Los runs cerrados no se reabren
        assert conn.execute("SELECT status FROM app.runs WHERE id = %s", (ids["legacy_run"],)).fetchone()[0] == "failed"

    # --- upgrade otra vez ----------------------------------------------------
    _alembic(scratch_db, "upgrade", "head")
    with _connect(scratch_db) as conn:
        assert NEW in _role_codes(conn, "curador_dedup")
        assert not _codes(conn) & set(LEGACY)
        # La revisión que el downgrade dejó con el permiso de respaldo vuelve a `hitl:error_review`
        assert conn.execute(
            "SELECT required_permission FROM app.approval_requests WHERE interrupt_id = 'later'",
        ).fetchone()[0] == NEW
