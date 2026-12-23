"""
Instancia única de Procrastinate, compartida por la api (que encola) y el
worker (que ejecuta).

Las tablas de Procrastinate viven en el schema `procrastinate` (ver la
migración 0002), por eso su connector fija ese `search_path`.
"""

from __future__ import annotations

import procrastinate
from procrastinate.app import WorkerOptions
from psycopg.conninfo import make_conninfo

from packages.platform.config import get_settings

PROCRASTINATE_SCHEMA = "procrastinate"

# Contrato entre quien encola (api) y quien ejecuta (worker). La api encola por
# nombre, sin importar el módulo de tareas (que en la fase 2 cargará el pipeline).
RUNS_QUEUE = "runs"
DIAGNOSTIC_TASK = "diagnostic_run"

# Pipeline de importación: lo ejecuta solo el worker-pipeline (imagen 2), que es
# el único que escucha esta cola. La api encola por nombre sin importar `packages.bulk_import`.
BULK_IMPORT_QUEUE = "bulk_import"
BULK_IMPORT_START_TASK = "bulk_import_start"
BULK_IMPORT_RESUME_TASK = "bulk_import_resume"

# Tareas periódicas del worker liviano (detección de runs huérfanos).
MAINTENANCE_QUEUE = "maintenance"


def _connector() -> procrastinate.PsycopgConnector:
    conninfo = make_conninfo(
        get_settings().psycopg_conninfo,
        options=f"-c search_path={PROCRASTINATE_SCHEMA}",
    )
    return procrastinate.PsycopgConnector(conninfo=conninfo)


def _worker_defaults() -> WorkerOptions:
    """
    Heartbeat y umbral de worker muerto, iguales para todos los workers.

    Cada worker, al arrancar, borra las filas de los workers sin heartbeat hace
    más de `stalled_worker_timeout` (por defecto 30 s), y sus jobs quedan con
    `worker_id = NULL`, que `get_stalled_jobs` informa como colgados sin mirar
    el tiempo. Si este valor fuera menor que el de `detect_orphan_runs`
    (`APP_STALLED_WORKER_SECONDS`), el umbral real sería el menor.
    """
    settings = get_settings()
    return {
        "update_heartbeat_interval": settings.worker_heartbeat_seconds,
        "stalled_worker_timeout": settings.stalled_worker_seconds,
    }


# `import_paths` le dice al worker dónde están registradas las tareas.
queue_app = procrastinate.App(
    connector=_connector(),
    import_paths=["apps.worker.tasks"],
    worker_defaults=_worker_defaults(),
)
