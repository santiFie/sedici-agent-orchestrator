"""Seed del catálogo de permisos y de los roles de sistema (admin, catalogador, revisor).

No crea usuarios: el primer admin se crea con `make platform-create-admin`.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from packages.platform.rbac.seed import seed_permissions

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    seed_permissions(op.get_bind())


def downgrade() -> None:
    op.execute("DELETE FROM app.roles WHERE is_system")
    op.execute("DELETE FROM app.permissions")
