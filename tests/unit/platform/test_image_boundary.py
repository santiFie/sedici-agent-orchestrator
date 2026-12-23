"""
La imagen 1 (api + worker liviano) no lleva `packages.bulk_import` (decisión D2).

Se verifica en un proceso aparte, con `sys.modules` limpio: importar la api o el
worker liviano no tiene que cargar ningún módulo de `packages.bulk_import` ni las tareas del pipeline.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_api_and_light_worker_do_not_import_core():
    code = (
        "import sys, apps.api.main, apps.worker.main, apps.worker.pipeline_runner;"
        "bad = sorted(m for m in sys.modules if m == 'packages.bulk_import' or m.startswith('packages.bulk_import.') or m == 'apps.worker.pipeline_tasks');"
        "print(','.join(bad))"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == ""
