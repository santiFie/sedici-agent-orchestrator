"""
Checkpointer de LangGraph en PostgreSQL (schema `langgraph`).

Lo comparten la migración `0004` (crea las tablas) y el `worker-pipeline`
(guarda y lee checkpoints). Los schemas `app`, `procrastinate` y `langgraph` no
tienen FKs entre sí: el único vínculo es lógico, `app.runs.thread_id = str(run.id)`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from packages.platform.config import get_settings

LANGGRAPH_SCHEMA = "langgraph"

# Pool chico: con concurrencia 1, el worker-pipeline guarda un checkpoint por
# paso; un par de conexiones extra cubren lecturas de estado y reintentos.
POOL_MAX_SIZE = 4


def checkpoint_conninfo() -> str:
    """Conninfo de psycopg con el search_path fijado en el schema `langgraph`."""
    return make_conninfo(
        get_settings().psycopg_conninfo,
        options=f"-c search_path={LANGGRAPH_SCHEMA}",
    )


def setup_checkpointer_schema() -> None:
    """
    Crea el schema `langgraph` y las tablas del checkpointer (idempotente).

    `PostgresSaver.setup()` usa `CREATE INDEX CONCURRENTLY`, que PostgreSQL no
    permite dentro de una transacción. Por eso no se ejecuta en la transacción de
    Alembic sino en una conexión propia en autocommit.
    """
    with psycopg.connect(get_settings().psycopg_conninfo, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {LANGGRAPH_SCHEMA}")
    with psycopg.connect(
        checkpoint_conninfo(), autocommit=True, prepare_threshold=0, row_factory=dict_row
    ) as conn:
        PostgresSaver(conn).setup()


@asynccontextmanager
async def open_checkpointer(max_size: int = POOL_MAX_SIZE) -> AsyncIterator[AsyncPostgresSaver]:
    """
    Abre un pool de conexiones al schema `langgraph` y devuelve el checkpointer.

    `autocommit=True`, `prepare_threshold=0` y `row_factory=dict_row` son los
    parámetros que exige `AsyncPostgresSaver`. No llama a `setup()`: las tablas
    las crea la migración `0004`.
    """
    pool = AsyncConnectionPool(
        checkpoint_conninfo(),
        max_size=max_size,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    await pool.open()
    try:
        yield AsyncPostgresSaver(pool)
    finally:
        await pool.close()
