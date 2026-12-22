"""Checkpointer de LangGraph (`langgraph-checkpoint-postgres`) en el schema `langgraph`.

Las tablas (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`,
`checkpoint_migrations`) las define la librería. `setup()` corre fuera de la
transacción de Alembic porque usa `CREATE INDEX CONCURRENTLY` (ver
`packages/platform/checkpoint`). Al actualizar `langgraph-checkpoint-postgres`,
agregar una revisión que vuelva a llamar a `setup_checkpointer_schema()`: aplica
solo las migraciones nuevas de la librería.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from packages.platform.checkpoint import LANGGRAPH_SCHEMA, setup_checkpointer_schema

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    setup_checkpointer_schema()


def downgrade() -> None:
    op.execute(f"DROP SCHEMA IF EXISTS {LANGGRAPH_SCHEMA} CASCADE")
