"""Tests del registro de jobs en disco (packages/bulk_import/clients/job_record.py, H7)."""

from __future__ import annotations

import os

import pytest

from packages.bulk_import.clients.job_record import JobRecord, JobRecordStore, fingerprint_files

_RECORD = JobRecord(
    service="deduplicator", base_url="http://b", job_id=42, fingerprint="abc",
    creation_date="2026-12-11T14:03:22Z", csv1_length=10_000, csv2_length=700,
)


@pytest.fixture
def store(tmp_path) -> JobRecordStore:
    return JobRecordStore.for_output(str(tmp_path / "nuevo" / "dedup.csv"))


def test_round_trip_next_to_the_output_without_leftovers(store, tmp_path):
    """
    Qué verifica: se lee lo mismo que se guardó, en un archivo junto al CSV (aunque el directorio no exista).
    Por qué importa: es lo único que sobrevive a un nodo que falla; un `.tmp` olvidado delataría una escritura no atómica.
    """
    store.save(_RECORD)
    assert store.load() == _RECORD
    assert os.listdir(tmp_path / "nuevo") == ["dedup.csv.job.json"]


def test_clear_forgets_the_job_and_is_repeatable(store):
    """Borrar dos veces no falla: el nodo puede repetirse después de haber descartado el job."""
    store.save(_RECORD)
    store.clear()
    store.clear()
    assert store.load() is None


@pytest.mark.parametrize("content", [b"", b'{"job_id": 4', b'{"job_id": 42}', b"\xff\xfe"],
                         ids=["vacio", "truncado", "incompleto", "no_utf8"])
def test_unreadable_record_is_ignored(store, content):
    """Un registro roto equivale a no tener registro: a lo sumo se reenvía un job, nunca falla el nodo."""
    store.save(_RECORD)
    with open(store.path, "wb") as fh:
        fh.write(content)
    assert store.load() is None


def test_save_failure_does_not_raise(tmp_path):
    """Si no se puede escribir el registro, el job ya enviado sigue su curso."""
    (tmp_path / "archivo").write_text("no es un directorio")
    JobRecordStore.for_output(str(tmp_path / "archivo" / "out.csv")).save(_RECORD)


def test_fingerprint_depends_on_content_order_and_boundaries(tmp_path):
    """
    Qué verifica: cambia con un byte, con el orden de los archivos y con el límite entre ellos, pero no con el nombre.
    Por qué importa: un falso "son iguales" reutilizaría el resultado de otras entradas.
    """
    def write(name: str, content: str) -> str:
        path = tmp_path / name
        path.write_text(content)
        return str(path)

    a, b = write("a", "xy"), write("b", "z")
    base = fingerprint_files((a, b))
    assert fingerprint_files((write("a2", "xy"), b)) == base
    assert base not in {
        fingerprint_files((b, a)),
        fingerprint_files((write("a3", "xY"), b)),
        fingerprint_files((write("c", "x"), write("d", "yz"))),
    }
