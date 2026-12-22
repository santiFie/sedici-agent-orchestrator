"""ArtifactStore de disco (packages/platform/artifacts.py, D8)."""

from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path

import pytest

from packages.platform.artifacts import ArtifactStore, UploadTooLargeError, safe_filename


@pytest.fixture
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(data_dir=tmp_path, max_upload_mb=1)


def test_upload_is_saved_in_inputs(store: ArtifactStore):
    run_id = uuid.uuid4()
    path = store.save_input(run_id, "../../etc/passwd", io.BytesIO(b"title\nx\n"))
    assert path.parent == store.paths(run_id).inputs
    assert path.name == "passwd"
    assert path.read_bytes() == b"title\nx\n"


def test_upload_over_the_limit_is_rejected_and_removed(store: ArtifactStore):
    run_id = uuid.uuid4()
    with pytest.raises(UploadTooLargeError):
        store.save_input(run_id, "big.csv", io.BytesIO(b"x" * (1024 * 1024 + 1)))
    assert not (store.paths(run_id).inputs / "big.csv").exists()


def test_only_existing_artifacts_are_listed_and_saf_is_zipped(store: ArtifactStore):
    run_id = uuid.uuid4()
    paths = store.prepare(run_id)
    (paths.artifacts / "dedup.csv").write_text("a,b\n")
    saf = paths.artifacts / "saf_output" / "item_000"
    saf.mkdir(parents=True)
    (saf / "dublin_core.xml").write_text("<dublin_core/>")

    assert [a.spec.key for a in store.list_artifacts(run_id)] == ["dedup", "saf"]
    zip_path, name = store.artifact_file(run_id, "saf")
    assert name == "saf_output.zip"
    with zipfile.ZipFile(zip_path) as archive:
        assert archive.namelist() == ["item_000/dublin_core.xml"]
    assert store.artifact_file(run_id, "mapfile") is None
    assert store.artifact_file(run_id, "../inputs") is None


def test_remove_work_keeps_inputs_and_artifacts(store: ArtifactStore):
    run_id = uuid.uuid4()
    paths = store.prepare(run_id)
    (paths.work / "generic_sedici.csv").write_text("x")
    store.remove_work(run_id)
    assert not paths.work.exists() and paths.inputs.exists() and paths.artifacts.exists()


def test_safe_filename():
    assert safe_filename("mi archivo (1).csv") == "mi_archivo_1_.csv"
    assert safe_filename("") == "archivo"
