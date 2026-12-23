"""
Tests de integración de las abstenciones (HITL) del `CrosswalkDedupSubgraph` con el backend real.

Reemplazan a los tests del agente LLM de recuperación de la deduplicación (eliminado). Verifican
que cada error del Deduplicador termine donde corresponde:

| Escenario                                  | Code                  | Camino                                  |
|--------------------------------------------|-----------------------|-----------------------------------------|
| `400` de datos en `csv_file2` o `csv_file1` | `DEDUP_DATA_REJECTED` | `ErrorReview`: CSV manual validado o abort |
| job `CANCELLED`                            | `DEDUP_JOB_FAILED`    | `ErrorReview`: reintentar más tarde      |
| credenciales inválidas                      | `DEDUP_AUTH_REJECTED` | fatal, sin revisión                      |

El `400` se fuerza después del sanitizer, alterando una copia: simula un
desfase entre la réplica de la validación y el backend, que es justamente lo
que el sanitizer no puede prever. Los mensajes del backend son los reales.

Requieren el backend de Crosswalk/Deduplicador (`make up`). El config de la
fuente viene en el estado: no se llama al LLM.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pandas as pd
import pytest
from langgraph.types import Command

from packages.bulk_import.clients.deduplicator_client import DeduplicatorClient
from packages.bulk_import.utils.config import config
from tests.integration.subgraphs.crosswalk_dedup_harness import (
    DOAJ_CONFIG,
    DOAJ_CSV,
    OAIDC_CONFIG,
    OAIDC_CSV,
    REVIEW_NODE,
    build_pipeline,
    requires_backend,
)

pytestmark = [pytest.mark.integration, requires_backend]


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _break_copy(key: str, backups: dict):
    """`after_sanitizer` que guarda la copia buena y deja vacío el título de la fila 2 de la copia `key`."""

    def after(state: dict, updates: dict) -> None:
        path = state[key]
        backups["valid"] = f"{path}.valid.csv"
        shutil.copy(path, backups["valid"])
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
        df.loc[1, "title"] = ""
        df.to_csv(path, index=False)
        backups["broken_hash"] = _sha(path)

    return after


def _evidence(payload: dict) -> dict:
    return {block["title"]: block for block in payload["evidence"]}


# ---------------------------------------------------------------------------
# 400 de datos: ErrorReview con evidencia y CSV manual
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rejected_source_copy_is_reviewed_and_fixed_with_a_manual_csv(monkeypatch, tmp_path):
    backups: dict = {}
    run = await build_pipeline(
        monkeypatch, tmp_path / "file2", OAIDC_CSV, OAIDC_CONFIG,
        after_sanitizer=_break_copy("dedup_source_csv_path", backups),
    )

    await run(run.state)

    # Se detiene en la revisión, con la fila y el campo que informó el backend real
    assert run.interrupt["node"] == REVIEW_NODE
    assert [o["id"] for o in run.interrupt["options"]] == ["provide_manual_csv", "abort"]
    err = run.paused_error()
    assert (err.code, err.context["file"], err.context["row"], err.context["field"]) == (
        "DEDUP_DATA_REJECTED", "csv_file2", 2, "title",
    )
    evidence = _evidence(run.interrupt)
    assert evidence["Rechazo del Deduplicador"]["items"]["Archivo"] == "ítems a importar (csv_file2)"
    assert "Fila 2 tal como se envió" in evidence
    assert "MetadataReconciliation" not in run.visited

    # Un CSV manual que sigue siendo inválido se vuelve a preguntar sin tocar la copia
    await run(Command(resume={"option_id": "provide_manual_csv", "values": {"csv_path": backups["valid"] + "x"}}))
    assert run.interrupt["node"] == REVIEW_NODE and "no existe" in run.interrupt["feedback"]
    broken = tmp_path / "broken.csv"
    shutil.copy(run.state["dedup_source_csv_path"], broken)
    await run(Command(resume={"option_id": "provide_manual_csv", "values": {"csv_path": str(broken)}}))
    assert run.interrupt["node"] == REVIEW_NODE and "no puede estar vacío" in run.interrupt["feedback"]
    assert _sha(run.state["dedup_source_csv_path"]) == backups["broken_hash"]

    # Un CSV manual válido resuelve: Deduplicate termina y la reconciliación corre
    values = await run(Command(resume={"option_id": "provide_manual_csv", "values": {"csv_path": backups["valid"]}}))

    assert run.interrupt is None
    assert "__error_handler__Deduplicate" in run.visited and "Deduplicate" in run.visited
    assert "MetadataReconciliation" in run.visited
    assert values["pipeline_status"] == "completed"
    assert Path(values["reconciled_csv_path"]).is_file()


@pytest.mark.asyncio
async def test_operator_abort_ends_without_reconciliation(monkeypatch, tmp_path):
    run = await build_pipeline(
        monkeypatch, tmp_path / "abort", OAIDC_CSV, OAIDC_CONFIG,
        after_sanitizer=_break_copy("dedup_source_csv_path", {}),
    )
    await run(run.state)
    assert run.interrupt["node"] == REVIEW_NODE

    values = await run(Command(resume={"option_id": "abort"}))

    assert (values["termination"]["kind"], values["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert values["pipeline_status"] == "failed"
    assert "MetadataReconciliation" not in run.visited


@pytest.mark.asyncio
async def test_rejected_sedici_copy_points_to_csv_file1(monkeypatch, tmp_path):
    backups: dict = {}
    run = await build_pipeline(
        monkeypatch, tmp_path / "file1", OAIDC_CSV, OAIDC_CONFIG,
        after_sanitizer=_break_copy("dedup_sedici_csv_path", backups),
    )

    await run(run.state)

    assert run.paused_error().context["file"] == "csv_file1"
    evidence = _evidence(run.interrupt)["Rechazo del Deduplicador"]["items"]
    assert evidence["Copia enviada"] == run.state["dedup_sedici_csv_path"]

    values = await run(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": backups["valid"], "target": "csv_file1"},
    }))

    assert run.interrupt is None
    assert values["pipeline_status"] == "completed"
    assert _sha(run.state["dedup_sedici_csv_path"]) == _sha(backups["valid"])


# ---------------------------------------------------------------------------
# Job cancelado: no es un problema de datos
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancelled_job_offers_retry_later(monkeypatch, tmp_path):
    """
    Se cancela el job (`PATCH`, lo mismo que haría un operador desde el backend) apenas se
    envía, antes de que `Deduplicate` empiece el polling. Se usa DOAJ para que el job dure lo
    suficiente.

    El backend puede perder la cancelación por una carrera (el motor pisa `cancelled`;
    ver relevamiento_backend_nacho.md §7.2): si el job igual termina, se repite el escenario.

    Corre con `astream(subgraphs=True)`, como el servidor de LangGraph. Antes de la
    mitigación del `error_handler` (`packages/bulk_import/errors/handler.py`), la revisión de la primera
    cancelación del proceso solía perderse por un bug de LangGraph que confunde ids de
    excepciones (§10.4 del informe de errores del Deduplicador).
    """
    original_wait = DeduplicatorClient._wait_for_job
    cancel = {"on": True}

    async def wait_after_cancel(self, job_id, *args, **kwargs):
        if cancel["on"]:
            await self._cancel_job(job_id)
        return await original_wait(self, job_id, *args, **kwargs)

    monkeypatch.setattr(DeduplicatorClient, "_wait_for_job", wait_after_cancel)

    for attempt in range(8):
        run = await build_pipeline(monkeypatch, tmp_path / f"cancel{attempt}", DOAJ_CSV, DOAJ_CONFIG)
        await run(run.state)
        if run.interrupt is not None:
            break
    else:
        pytest.skip("El backend perdió la cancelación en los 8 intentos")

    assert run.interrupt["node"] == REVIEW_NODE
    assert [o["id"] for o in run.interrupt["options"]] == ["retry_later", "abort"]
    assert run.paused_error().code == "DEDUP_JOB_FAILED"

    cancel["on"] = False
    values = await run(Command(resume={"option_id": "retry_later"}))

    assert run.interrupt is None
    assert values["pipeline_status"] == "completed"


# ---------------------------------------------------------------------------
# Credenciales: fatal, sin revisión
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invalid_credentials_are_fatal_without_review(monkeypatch, tmp_path):
    def wrong_password(state: dict, updates: dict) -> None:
        # Después del crosswalk real: solo el login del Deduplicador ve la contraseña inválida
        monkeypatch.setattr(config, "CROSSWALK_API_PASSWORD", "contraseña-de-prueba-invalida")

    run = await build_pipeline(
        monkeypatch, tmp_path / "auth", OAIDC_CSV, OAIDC_CONFIG, after_sanitizer=wrong_password,
    )

    values = await run(run.state)

    assert run.interrupt is None
    assert REVIEW_NODE not in run.visited
    assert "MetadataReconciliation" not in run.visited
    termination = values["termination"]
    assert (termination["kind"], termination["code"], termination["node"]) == (
        "fatal", "DEDUP_AUTH_REJECTED", "Deduplicate",
    )
    assert values["pipeline_status"] == "failed"
