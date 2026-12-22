"""Schema de Procrastinate (cola de jobs) en su propio schema `procrastinate`.

Se aplica el `schema.sql` que trae la versión instalada de Procrastinate.
Cuando se actualice Procrastinate, sus migraciones SQL
(`procrastinate.schema.SchemaManager.get_migrations_path()`) se agregan como
nuevas revisiones de Alembic (ver docs/platform/base-de-datos.md).

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from procrastinate.schema import SchemaManager

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PROCRASTINATE_SCHEMA = "procrastinate"


def upgrade() -> None:
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {PROCRASTINATE_SCHEMA}")
    # El SQL de Procrastinate no califica los nombres con schema: se crea donde
    # apunte el search_path. Se ejecuta con el driver crudo (psycopg) para que
    # SQLAlchemy no interprete los ':' y '%' del código PL/pgSQL como parámetros.
    driver_conn = op.get_bind().connection.driver_connection
    with driver_conn.cursor() as cursor:
        cursor.execute(f"SET LOCAL search_path TO {PROCRASTINATE_SCHEMA}")
        cursor.execute(SchemaManager.get_schema())
        cursor.execute("SET LOCAL search_path TO DEFAULT")


def downgrade() -> None:
    op.execute(f"DROP SCHEMA IF EXISTS {PROCRASTINATE_SCHEMA} CASCADE")
