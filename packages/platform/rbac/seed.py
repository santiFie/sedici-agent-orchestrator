"""
Seed idempotente del catálogo de permisos y de los roles de sistema.

Lo usan las migraciones de Alembic (conexión sync). Se puede ejecutar
cuantas veces haga falta: inserta lo que falte y no borra nada, así los
cambios que un admin haga desde la UI sobre roles no de sistema se respetan.
"""

from __future__ import annotations

from sqlalchemy import Connection, text

from packages.platform.rbac.permissions import PERMISSIONS, SYSTEM_ROLES


def seed_permissions(conn: Connection) -> None:
    for code, description in PERMISSIONS.items():
        conn.execute(
            text(
                "INSERT INTO app.permissions (id, code, description) "
                "VALUES (gen_random_uuid(), :code, :description) "
                "ON CONFLICT (code) DO UPDATE SET description = EXCLUDED.description"
            ),
            {"code": code, "description": description},
        )

    for name, (description, codes) in SYSTEM_ROLES.items():
        conn.execute(
            text(
                "INSERT INTO app.roles (id, name, description, is_system) "
                "VALUES (gen_random_uuid(), :name, :description, true) "
                "ON CONFLICT (name) DO NOTHING"
            ),
            {"name": name, "description": description},
        )
        for code in codes:
            conn.execute(
                text(
                    "INSERT INTO app.role_permissions (role_id, permission_id) "
                    "SELECT r.id, p.id FROM app.roles r, app.permissions p "
                    "WHERE r.name = :name AND p.code = :code "
                    "ON CONFLICT DO NOTHING"
                ),
                {"name": name, "code": code},
            )
