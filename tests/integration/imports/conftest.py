"""
Fixtures de los tests de integración del runner de importaciones.

Necesitan solo el PostgreSQL de la plataforma con las migraciones aplicadas
(`make platform-up`, o `docker compose -f docker-compose.platform.yml up -d postgres`
+ `make platform-migrate`). No usan la api, el worker, LLMs ni DSpace: el grafo
es uno de prueba con un `interrupt()`. Si la base no responde, se saltean.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio

# Desde el host, el Postgres de la plataforma está en el puerto 5433.
os.environ.setdefault("APP_DATABASE_URL", "postgresql+psycopg://platform:platform@localhost:5433/platform")

from packages.platform.artifacts import ArtifactStore  # noqa: E402
from packages.platform.auth import service as auth  # noqa: E402
from packages.platform.config import get_settings  # noqa: E402
from packages.platform.db.models import Run, User  # noqa: E402
from packages.platform.db.session import dispose_engine, session_scope  # noqa: E402
from packages.platform.imports import BULK_IMPORT_KIND  # noqa: E402
from packages.platform.rbac import service as rbac  # noqa: E402
from packages.platform.runs import service as runs  # noqa: E402


def _database_ready() -> bool:
    try:
        with psycopg.connect(get_settings().psycopg_conninfo, connect_timeout=2) as conn:
            return conn.execute("SELECT to_regclass('app.approval_requests')").fetchone()[0] is not None
    except psycopg.Error:
        return False


@pytest.fixture(autouse=True)
def _require_database() -> None:
    if not _database_ready():
        pytest.skip("PostgreSQL de la plataforma no disponible o sin migrar (make platform-up)")


@pytest_asyncio.fixture
async def db_engine() -> AsyncIterator[None]:
    yield
    await dispose_engine()


@pytest.fixture
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(data_dir=tmp_path)


@pytest_asyncio.fixture
async def user(db_engine) -> User:
    async with session_scope() as session:
        roles = await rbac.get_roles_by_names(session, ["catalogador"])
        created = await auth.create_user(
            session, email=f"it-{uuid.uuid4().hex[:8]}@sedici.test", full_name="Integración", roles=roles
        )
    return created


@pytest_asyncio.fixture
async def make_import_run(user: User, store: ArtifactStore):
    """Crea un run de importación en cola con sus CSV de entrada en `store`."""

    async def _make() -> Run:
        async with session_scope() as session:
            run = await runs.create_run(session, kind=BULK_IMPORT_KIND, created_by=user.id)
            run.input = {
                "params": {"source_name": "it", "dspace_collection": str(uuid.uuid4())},
                "files": {"source_csv": "source.csv", "repository_csv": "sedici_export.csv"},
            }
        paths = store.prepare(run.id)
        (paths.inputs / "source.csv").write_text("title\nUn título\n")
        (paths.inputs / "sedici_export.csv").write_text("dc.title,dc.identifier.uri\nT,http://x\n")
        return run

    return _make
