"""Permiso `hitl:error_review` para la revisión genérica de errores del pipeline (spec 015).

El contrato de errores de `packages.bulk_import` reemplazó los HITL `dedup_error_review` y
`dspace_target_review` por un único `error_review` (`ErrorReview[<nodo>]`). Esta
migración:

1. Crea `hitl:error_review` y se lo da a `admin` y a todo rol que tenía alguno de
   los permisos retirados (respeta las asignaciones hechas a mano).
2. Pasa a `hitl:error_review` las solicitudes `error_review` pendientes que se
   crearon antes de esta migración con el permiso de respaldo `admin:roles.manage`
   (el tipo no tenía permiso propio): así las ve quien resuelve revisiones.
3. Cierra los runs que quedaron pausados en un HITL de un tipo retirado: el nodo
   en el que se pausaron ya no existe, así que responder rompería la reanudación.
   Sus solicitudes pendientes pasan a `cancelled` y el run a `failed` (no
   retomable), con el motivo en la bitácora y en la auditoría.
4. Borra `hitl:dedup_review` y `hitl:dspace_target` (el `ON DELETE CASCADE` quita
   sus asignaciones).

Los códigos van literales, no importados del catálogo: una migración aplicada no
tiene que cambiar si el catálogo cambia.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-21
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_PERMISSION = "hitl:error_review"
NEW_PERMISSION_DESCRIPTION = "Resolver las revisiones de errores del pipeline (reintentar, corregir o cancelar)"

# Permiso retirado → descripción original (el downgrade los recrea con ella)
LEGACY_PERMISSIONS = {
    "hitl:dedup_review": "Resolver errores de la deduplicación (propuesta o CSV corregido)",
    "hitl:dspace_target": "Revisar el destino en DSpace (credenciales o colección)",
}
LEGACY_KINDS = ("dedup_error_review", "dspace_target_review")
NEW_KIND = "error_review"

# Permiso de respaldo de un tipo sin permiso propio: lo tenían las `error_review` antes
# de esta migración y lo vuelven a tener si se vuelve atrás
UNMAPPED_KIND_PERMISSION = "admin:roles.manage"

CLOSED_RUN_MESSAGE = (
    "El pipeline cambió (contrato de errores) y esta revisión ya no existe. "
    "La importación no se puede retomar: lanzala de nuevo."
)
AUDIT_ACTION = "imports.closed_by_migration"


def upgrade() -> None:
    conn = op.get_bind()
    _create_permission(conn, NEW_PERMISSION, NEW_PERMISSION_DESCRIPTION)
    _grant_to_roles_with(conn, NEW_PERMISSION, holders=list(LEGACY_PERMISSIONS))
    conn.execute(
        sa.text(
            "INSERT INTO app.role_permissions (role_id, permission_id) "
            "SELECT r.id, p.id FROM app.roles r, app.permissions p "
            "WHERE r.name = 'admin' AND p.code = :code ON CONFLICT DO NOTHING"
        ),
        {"code": NEW_PERMISSION},
    )
    conn.execute(
        sa.text(
            "UPDATE app.approval_requests SET required_permission = :code "
            "WHERE status = 'pending' AND kind = :kind AND required_permission = :fallback"
        ),
        {"code": NEW_PERMISSION, "kind": NEW_KIND, "fallback": UNMAPPED_KIND_PERMISSION},
    )
    _close_runs_waiting_on_legacy_kinds(conn)
    conn.execute(
        sa.text("DELETE FROM app.permissions WHERE code = ANY(:codes)"),
        {"codes": list(LEGACY_PERMISSIONS)},
    )


def downgrade() -> None:
    conn = op.get_bind()
    for code, description in LEGACY_PERMISSIONS.items():
        _create_permission(conn, code, description)
        _grant_to_roles_with(conn, code, holders=[NEW_PERMISSION])
    conn.execute(
        sa.text(
            "UPDATE app.approval_requests SET required_permission = :fallback "
            "WHERE status = 'pending' AND required_permission = :code"
        ),
        {"fallback": UNMAPPED_KIND_PERMISSION, "code": NEW_PERMISSION},
    )
    conn.execute(sa.text("DELETE FROM app.permissions WHERE code = :code"), {"code": NEW_PERMISSION})
    # Los runs cerrados por el upgrade no se reabren: su checkpoint apunta a nodos que no existen.


def _create_permission(conn: sa.Connection, code: str, description: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO app.permissions (id, code, description) "
            "VALUES (gen_random_uuid(), :code, :description) "
            "ON CONFLICT (code) DO UPDATE SET description = EXCLUDED.description"
        ),
        {"code": code, "description": description},
    )


def _grant_to_roles_with(conn: sa.Connection, code: str, *, holders: list[str]) -> None:
    """Da `code` a todo rol que tenga alguno de los permisos `holders`."""
    conn.execute(
        sa.text(
            "INSERT INTO app.role_permissions (role_id, permission_id) "
            "SELECT DISTINCT rp.role_id, target.id "
            "FROM app.role_permissions rp "
            "JOIN app.permissions held ON held.id = rp.permission_id "
            "CROSS JOIN app.permissions target "
            "WHERE held.code = ANY(:holders) AND target.code = :code "
            "ON CONFLICT DO NOTHING"
        ),
        {"holders": holders, "code": code},
    )


def _close_runs_waiting_on_legacy_kinds(conn: sa.Connection) -> None:
    """Cierra los runs en pausa en un HITL retirado, como lo haría `runs.fail_run` (FR-003a)."""
    affected = conn.execute(
        sa.text(
            "SELECT a.run_id, array_agg(DISTINCT a.kind ORDER BY a.kind) AS kinds "
            "FROM app.approval_requests a JOIN app.runs r ON r.id = a.run_id "
            "WHERE r.status = 'waiting_approval' AND a.status = 'pending' AND a.kind = ANY(:kinds) "
            "GROUP BY a.run_id"
        ),
        {"kinds": list(LEGACY_KINDS)},
    ).all()

    for run_id, kinds in affected:
        params = {"run_id": run_id}
        conn.execute(
            sa.text("UPDATE app.approval_requests SET status = 'cancelled' WHERE run_id = :run_id AND status = 'pending'"),
            params,
        )
        conn.execute(
            sa.text(
                "UPDATE app.runs SET status = 'failed', resumable = false, finished_at = now(), error = :message "
                "WHERE id = :run_id"
            ),
            {**params, "message": CLOSED_RUN_MESSAGE},
        )
        for event_type, payload in (("error", {"message": CLOSED_RUN_MESSAGE}), ("status", {"status": "failed"})):
            conn.execute(
                sa.text(
                    "INSERT INTO app.run_events (run_id, type, payload) "
                    "VALUES (:run_id, :type, CAST(:payload AS jsonb))"
                ),
                {**params, "type": event_type, "payload": json.dumps(payload)},
            )
        conn.execute(
            sa.text(
                "INSERT INTO app.audit_events (actor_id, action, target, data) "
                "VALUES (NULL, :action, :target, CAST(:data AS jsonb))"
            ),
            {
                "action": AUDIT_ACTION,
                "target": str(run_id),
                "data": json.dumps({"migration": revision, "kinds": list(kinds)}),
            },
        )
