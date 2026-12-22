"""
Entorno de Alembic.

- La URL sale de `APP_DATABASE_URL` (misma configuración que la api y el worker).
- Las tablas de la app viven en el schema `app`, y la tabla de versiones de
  Alembic también (`app.alembic_version`).
- El autogenerate solo mira el schema `app`: los schemas `procrastinate` y
  `langgraph` los administran sus propias librerías.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, text

import packages.platform.db.models  # noqa: F401  (registra las tablas en Base.metadata)
from packages.platform.config import get_settings
from packages.platform.db.base import APP_SCHEMA, Base

config = context.config
target_metadata = Base.metadata


def include_name(name: str | None, type_: str, parent_names: dict) -> bool:
    if type_ == "schema":
        return name == APP_SCHEMA
    return True


def run_migrations_online() -> None:
    engine = create_engine(get_settings().database_url)
    with engine.connect() as connection:
        # El schema tiene que existir antes de que Alembic cree su tabla de versiones.
        connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {APP_SCHEMA}"))
        connection.commit()

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema=APP_SCHEMA,
            include_schemas=True,
            include_name=include_name,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise SystemExit("El modo offline de Alembic no está soportado; corré las migraciones contra la base.")

run_migrations_online()
