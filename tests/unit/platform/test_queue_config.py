"""Configuración de los workers de Procrastinate (packages/platform/queue.py)."""

from __future__ import annotations

from packages.platform.config import get_settings
from packages.platform.queue import queue_app


def test_worker_pruning_and_orphan_detection_share_the_same_threshold():
    """
    Cada worker, al arrancar, borra los workers sin heartbeat hace más de
    `stalled_worker_timeout`, y sus jobs quedan con worker_id NULL (que
    `get_stalled_jobs` informa como colgados sin mirar el tiempo). Si fuera menor
    que `APP_STALLED_WORKER_SECONDS`, `detect_orphan_runs` usaría el menor.
    """
    settings = get_settings()
    assert queue_app.worker_defaults["stalled_worker_timeout"] == settings.stalled_worker_seconds
    assert queue_app.worker_defaults["update_heartbeat_interval"] == settings.worker_heartbeat_seconds
    assert settings.worker_heartbeat_seconds * 3 <= settings.stalled_worker_seconds
