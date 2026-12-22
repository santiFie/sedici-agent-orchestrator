"""
Escucha de eventos de runs con LISTEN/NOTIFY de PostgreSQL.

Cada cliente SSE abre una conexión psycopg dedicada (fuera del pool de
SQLAlchemy, porque LISTEN necesita una conexión fija y en autocommit) y
espera notificaciones del canal `run_events`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg

from packages.platform.config import get_settings
from packages.platform.runs.service import RUN_EVENTS_CHANNEL


class RunEventListener:
    """Avisa cuando hay eventos nuevos de un run (no trae el contenido)."""

    def __init__(self, conn: psycopg.AsyncConnection, run_id: uuid.UUID) -> None:
        self._conn = conn
        self._run_id = str(run_id)

    async def wait(self, timeout: float) -> bool:
        """
        Espera hasta `timeout` segundos. Devuelve True si llegó una notificación
        de este run; False si se cumplió el tiempo (sirve para mandar heartbeats).
        """
        # Con `timeout`, psycopg corta la iteración sola; las notificaciones de
        # otros runs se descartan y se sigue esperando dentro del mismo plazo.
        async for notify in self._conn.notifies(timeout=timeout):
            if notify.payload == self._run_id:
                return True
        return False


@asynccontextmanager
async def listen_run_events(run_id: uuid.UUID) -> AsyncIterator[RunEventListener]:
    conn = await psycopg.AsyncConnection.connect(get_settings().psycopg_conninfo, autocommit=True)
    try:
        await conn.execute(f"LISTEN {RUN_EVENTS_CHANNEL}")
        yield RunEventListener(conn, run_id)
    finally:
        await conn.close()
