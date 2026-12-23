"""
Reanudación de una deduplicación contra el backend real (H7).

Los tests unitarios (`tests/unit/clients/test_job_resume.py`) simulan el backend. Este comprueba lo que
un doble no puede: que un proceso muerto de golpe deja un registro utilizable y que el backend real
devuelve un `creation_date` estable, del que depende reconocer el job.

Requiere el backend de Crosswalk/Deduplicador (`make up`). No usa LLM.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from packages.bulk_import.clients.job_record import JobRecord, JobRecordStore
from packages.bulk_import.nodes.dedup_node import deduplicate
from packages.bulk_import.utils.config import config

_ROOT = Path(__file__).resolve().parents[3]
_RUN_NODE = "import asyncio, json, sys; from packages.bulk_import.nodes.dedup_node import deduplicate; asyncio.run(deduplicate(json.loads(sys.argv[1])))"


def _reachable() -> bool:
    try:
        httpx.get(config.CROSSWALK_API_URL, timeout=3)
        return True
    except httpx.HTTPError:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _reachable(), reason="El backend de Crosswalk/Deduplicador no está levantado"),
]


def _write_csv(path: Path, prefix: str, rows: int) -> str:
    lines = ["id,title,author,date,type"]
    lines += [f"{prefix}{n},Estudio numero {n} sobre sistemas {prefix},\"Perez, Juan{n}\",2020,Articulo" for n in range(rows)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _wait_for_record(store: JobRecordStore, process: subprocess.Popen) -> JobRecord:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if record := store.load():
            return record
        assert process.poll() is None, "el proceso terminó antes de registrar el job"
        time.sleep(0.1)
    raise AssertionError("el job no se registró en 60 s")


@pytest.mark.asyncio
async def test_killed_process_resumes_the_same_job(tmp_path):
    """
    Qué verifica: tras un SIGKILL en plena deduplicación, el nodo retoma el mismo job y obtiene el resultado.
    Por qué importa: una deduplicación grande dura decenas de minutos; antes se recalculaba desde cero.
    """
    state = {
        "source_name": "h7-resume",
        "generic_sedici_csv_path": _write_csv(tmp_path / "sedici.csv", "s", 1_000),
        "generic_source_csv_path": _write_csv(tmp_path / "source.csv", "o", 100),
        "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
    }
    store = JobRecordStore.for_output(state["dedup_output_csv_path"])

    process = subprocess.Popen([sys.executable, "-c", _RUN_NODE, json.dumps(state)], cwd=_ROOT, env=dict(os.environ))
    try:
        sent = _wait_for_record(store, process)
        time.sleep(3)  # que el proceso esté esperando el job
        assert process.poll() is None, "la deduplicación terminó antes de poder interrumpirla"
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait()
    assert not os.path.exists(state["dedup_output_csv_path"])

    result = await deduplicate(state)

    assert result["node_errors"] == {"Deduplicate": None}
    assert os.path.getsize(state["dedup_output_csv_path"]) > 0
    assert store.load() == sent, "se envió otro job en lugar de retomar el registrado"
