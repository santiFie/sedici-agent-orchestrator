"""
Punto de entrada del worker.

    procrastinate --app=apps.worker.main.app worker --concurrency=2

Importa la instancia compartida de Procrastinate y registra las tareas.
"""

from apps.worker import tasks  # noqa: F401  (registra las tareas en queue_app)
from packages.platform.queue import queue_app

app = queue_app
