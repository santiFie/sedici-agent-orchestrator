"""
Base declarativa de SQLAlchemy.

Todas las tablas de la aplicación viven en el schema `app` de PostgreSQL.
Procrastinate usa su propio schema (`procrastinate`) y el checkpointer de
LangGraph usará `langgraph` (fase 2), así una sola base aloja todo sin
mezclar tablas.
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

APP_SCHEMA = "app"

# Nombres de constraints deterministas: Alembic los necesita para generar
# migraciones reproducibles (sobre todo al borrar o renombrar constraints).
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(schema=APP_SCHEMA, naming_convention=NAMING_CONVENTION)
