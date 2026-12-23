"""
Tests de integración contra el **servidor de LangGraph** (`langgraph dev`) y los servicios reales.

Requieren `make up` (el servidor en :2024, DSpace, MinIO, el backend de Crosswalk/Deduplicador y,
para la ruta de PDFs, el extractor). El servidor tiene que correr **sin `--allow-blocking`**: así
BlockBuster levanta `BlockingError` ante cualquier E/S bloqueante dentro del event loop y la
corrida falla. Estos tests son el chequeo de que la migración async no dejó ninguna.

Ninguno hace la importación definitiva: las corridas completas se detienen en `ApproveImport`
(después del dry-run real contra DSpace) y se rechazan.
"""

from __future__ import annotations

import glob
import os
import shutil
import socket
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA = PROJECT_ROOT / "tests" / "data"
SERVER_URL = os.getenv("LANGGRAPH_SERVER_URL", "http://localhost:2024")
TARGET_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"

def _server_up() -> bool:
    try:
        return httpx.get(f"{SERVER_URL}/ok", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def _allow_blocking_enabled() -> bool:
    """True si el `langgraph dev` en ejecución se lanzó con `--allow-blocking` (BlockBuster apagado)."""
    out = subprocess.run(["pgrep", "-af", "langgraph dev"], capture_output=True, text=True).stdout
    return "--allow-blocking" in out


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _server_up(), reason="El servidor de LangGraph no está levantado (make up)"),
    pytest.mark.skipif(
        _server_up() and _allow_blocking_enabled(),
        reason="El servidor corre con --allow-blocking: BlockBuster está apagado y el test no demuestra nada",
    ),
]


@pytest.fixture(scope="module")
def api() -> httpx.Client:
    with httpx.Client(base_url=SERVER_URL, timeout=600) as client:
        yield client


def _run(api: httpx.Client, *, input: dict | None = None, resume: dict | None = None, thread: str | None = None) -> tuple[str, dict[str, Any]]:
    """Ejecuta o reanuda un thread y devuelve `(thread_id, estado final)`. Falla si la corrida lanzó una excepción."""
    thread = thread or api.post("/threads", json={}).json()["thread_id"]
    body: dict[str, Any] = {"assistant_id": "supervisor"}
    if input is not None:
        body["input"] = input
    if resume is not None:
        body["command"] = {"resume": resume}
    response = api.post(f"/threads/{thread}/runs/wait", json=body)
    result = response.json()
    assert response.status_code == 200, result
    # Una excepción del nodo (por ejemplo, `BlockingError` de BlockBuster) llega como `__error__`
    assert "__error__" not in result, result.get("__error__")
    return thread, result


def _interrupt_kind(result: dict[str, Any]) -> str | None:
    interrupts = result.get("__interrupt__")
    return interrupts[0]["value"].get("kind") if interrupts else None


def _reject_import(api: httpx.Client, thread: str) -> dict[str, Any]:
    _, result = _run(api, resume={"option_id": "reject"}, thread=thread)
    return result


def _base_input(workspace: Path, source_name: str) -> dict[str, Any]:
    return {
        "source_name": source_name,
        "repository_csv_path": str(DATA / "crosswalk_dedup" / "repository" / "sedici_sample.csv"),
        "workspace_dir": str(workspace),
        "dspace_collection": TARGET_COLLECTION,
        "enrichment_enabled": False,
    }


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Corridas por el servidor
# ---------------------------------------------------------------------------

def test_missing_minio_bucket_is_reported_without_blocking_errors(api, tmp_path):
    """PDFIngest (async, MinIO en hilos) por el servidor: un bucket inexistente termina como `MINIO_BUCKET_NOT_FOUND`."""
    _, result = _run(api, input={
        **_base_input(tmp_path / "ws", "bucket_inexistente"),
        "input_source_type": "pdf_minio",
        "minio_bucket": f"no-existe-{uuid.uuid4().hex}",
        "minio_prefix": "",
    })

    assert result["termination"]["code"] == "MINIO_BUCKET_NOT_FOUND"
    assert result["pipeline_status"] == "failed"


@pytest.mark.skipif(not _reachable("localhost", 8000), reason="El backend de Crosswalk/Deduplicador no está levantado")
@pytest.mark.skipif(not _reachable("localhost", 8080), reason="DSpace no está levantado")
@pytest.mark.parametrize("enrichment", [False, True], ids=["sin_enriquecimiento", "con_enriquecimiento"])
def test_csv_pipeline_reaches_import_approval(api, tmp_path, enrichment):
    """
    Pipeline completo desde un CSV: crosswalk, dedup, reconciliación, SAF, validación del destino
    y dry-run reales, todo por el servidor sin `--allow-blocking`. Se detiene en la aprobación.

    El config de crosswalk de la fuente se deja junto al CSV con el nombre que espera el nodo, así
    se reutiliza y la fuente no pasa por el LLM. Tiene que cubrir las columnas críticas: con una
    ausente el nodo descarta el config y genera otro.
    """
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    shutil.copy(DATA / "crosswalk_dedup" / "source_inputs" / "springer_sample.csv", source_dir / "springer_sample.csv")
    shutil.copy(DATA / "crosswalk_dedup" / "configs" / "crosswalk_config_springer_complete.json", source_dir / "crosswalk_config_springer.json")

    thread, result = _run(api, input={
        **_base_input(tmp_path / "ws", "springer"),
        "input_source_type": "csv",
        "source_csv_path": str(source_dir / "springer_sample.csv"),
        "enrichment_enabled": enrichment,
    })

    assert _interrupt_kind(result) == "approve_import"
    assert os.path.isdir(result["saf_output_path"])
    if enrichment:
        assert result["enrichment_stats"]["total"] == 3
        assert result["enrichment_stats"]["errors"] == 0

    final = _reject_import(api, thread)
    assert final["termination"]["code"] == "IMPORT_REJECTED"


@pytest.mark.skipif(not _reachable("localhost", 9003), reason="MinIO no está levantado")
@pytest.mark.skipif(not _reachable("localhost", 9600), reason="El extractor de metadatos no está levantado")
@pytest.mark.skipif(not _reachable("localhost", 8000), reason="El backend de Crosswalk/Deduplicador no está levantado")
@pytest.mark.skipif(not _reachable("localhost", 8080), reason="DSpace no está levantado")
def test_pdf_pipeline_reaches_import_approval(api, tmp_path):
    """Pipeline completo desde PDFs de un bucket temporal de MinIO: extractor real, curación, crosswalk, dedup y dry-run."""
    from packages.bulk_import.nodes.ingest_nodes import _build_minio_client

    minio = _build_minio_client()
    bucket = f"h5-srv-{uuid.uuid4().hex[:8]}"
    minio.make_bucket(bucket)
    try:
        for pdf in sorted(glob.glob(str(DATA / "ingest" / "curation" / "39-*.pdf"))):
            minio.fput_object(bucket, os.path.basename(pdf), pdf)

        thread, result = _run(api, input={
            **_base_input(tmp_path / "ws", "pdfs"),
            "input_source_type": "pdf_minio",
            "minio_bucket": bucket,
            "minio_prefix": "",
        })

        assert _interrupt_kind(result) == "approve_import"
        assert _reject_import(api, thread)["termination"]["code"] == "IMPORT_REJECTED"
    finally:
        for obj in minio.list_objects(bucket):
            minio.remove_object(bucket, obj.object_name)
        minio.remove_bucket(bucket)
