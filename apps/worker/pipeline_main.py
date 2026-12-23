"""
Punto de entrada del worker-pipeline (imagen 2).

    procrastinate --app=apps.worker.pipeline_main.app worker --queues=bulk_import --concurrency=1

Registra las tareas del pipeline (que importan `packages.bulk_import`) sobre la misma instancia
de Procrastinate que usan la api y el worker liviano. Solo escucha la cola
`bulk_import`.
"""

from apps.worker import pipeline_tasks  # noqa: F401  (registra las tareas en queue_app)
from packages.platform.queue import queue_app

app = queue_app
