"""Contrato de un run de importación (packages/platform/imports)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from packages.platform.artifacts import ArtifactStore
from packages.platform.imports import ImportParams, build_graph_input, classify_final_state, orphan_outcome

COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"


def _params(**overrides):
    return {"source_name": "unlp_doaj", "dspace_collection": COLLECTION, **overrides}


def test_pdf_minio_requires_bucket():
    with pytest.raises(ValidationError, match="bucket"):
        ImportParams.model_validate(_params(input_source_type="pdf_minio"))
    assert ImportParams.model_validate(_params(input_source_type="pdf_minio", minio_bucket="b")).minio_bucket == "b"


@pytest.mark.parametrize("bad", [
    {"source_name": "con espacios"},
    {"dspace_collection": "no-es-uuid"},
    {"umbral_seguro": 40, "umbral_revision": 30},
    {"umbral_revision": 101},
])
def test_invalid_params_are_rejected(bad):
    with pytest.raises(ValidationError):
        ImportParams.model_validate(_params(**bad))


def test_graph_input_points_work_and_artifacts_to_the_run_folders(tmp_path: Path):
    run_id = uuid.uuid4()
    paths = ArtifactStore(data_dir=tmp_path).paths(run_id)
    state = build_graph_input(
        {"params": _params(), "files": {"source_csv": "source.csv", "repository_csv": "sedici_export.csv"}},
        paths,
    )
    assert state["workspace_dir"] == str(paths.work)
    assert state["source_csv_path"] == str(paths.inputs / "source.csv")
    assert state["repository_csv_path"] == str(paths.inputs / "sedici_export.csv")
    for key in ("dedup_output_csv_path", "pending_to_review_csv_path", "sedici_ready_csv_path",
                "saf_output_path", "import_mapfile_path"):
        assert state[key].startswith(str(paths.artifacts)), key
    assert state["dspace_collection"] == COLLECTION
    assert state["umbral_seguro"] == 10 and state["umbral_revision"] == 30


def test_graph_input_for_pdf_minio(tmp_path: Path):
    paths = ArtifactStore(data_dir=tmp_path).paths(uuid.uuid4())
    state = build_graph_input(
        {"params": _params(input_source_type="pdf_minio", minio_bucket="importacion", minio_prefix="lote1/"),
         "files": {"repository_csv": "sedici_export.csv"}},
        paths,
    )
    assert state["minio_bucket"] == "importacion" and state["minio_prefix"] == "lote1/"
    assert state["source_csv_path"] == ""


@pytest.mark.parametrize("values, expected", [
    ({"pipeline_status": "completed"}, "succeeded"),
    ({"pipeline_status": "completed", "termination": {"kind": "empty_batch", "message": "nada"}}, "succeeded"),
    ({"pipeline_status": "failed", "termination": {"kind": "human_abort", "message": "rechazada"}}, "cancelled"),
    ({"pipeline_status": "failed", "termination": {"kind": "fatal", "message": "DSpace caído"}}, "failed"),
    ({}, "failed"),
])
def test_final_state_maps_to_run_status(values, expected):
    status, message, result = classify_final_state(values)
    assert status == expected
    if expected == "cancelled":
        assert message == "rechazada"
    assert "outcome" in result


# ─── Runs huérfanos (detect_orphan_runs) ──────────────────────────────────────


def test_orphan_running_run_is_resumable():
    message, resumable = orphan_outcome("running", "Deduplicate", has_queued_job=False)
    assert resumable is True
    assert "Deduplicate" in message


def test_orphan_running_inside_import_to_dspace_is_not_resumable():
    message, resumable = orphan_outcome("running", "ImportToDspace", has_queued_job=False)
    assert resumable is False
    assert "DSpace" in message


def test_orphan_queued_run_without_another_job_is_interrupted():
    # El worker tomó el job y murió antes de marcar el run como running.
    message, resumable = orphan_outcome("queued", "ImportToDspace", has_queued_job=False)
    assert resumable is True  # el tramo no llegó a empezar: el nodo anterior no cuenta
    assert "antes de empezar" in message


def test_orphan_queued_run_with_a_newer_job_is_left_alone():
    # Job viejo colgado; el run ya se volvió a encolar y su job nuevo espera el lock.
    assert orphan_outcome("queued", None, has_queued_job=True) is None


@pytest.mark.parametrize("status", ["waiting_approval", "succeeded", "failed", "cancelled", "interrupted"])
def test_orphan_closed_or_paused_runs_are_left_alone(status):
    assert orphan_outcome(status, "Deduplicate", has_queued_job=False) is None
