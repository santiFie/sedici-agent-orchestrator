"""Tests de `RowResultStore`: resultados por fila que permiten retomar un nodo (spec 019, D7)."""

from __future__ import annotations

import pytest

from packages.bulk_import.utils.row_results import RowResultStore


@pytest.fixture
def store(tmp_path):
    return RowResultStore(str(tmp_path / "results.jsonl"))


def test_round_trip_by_batches(store):
    store.start("csv-1", {})
    store.append({0: {"status": "ok", "título": "Año"}})
    store.append({5: {"status": "error"}})
    expected = {0: {"status": "ok", "título": "Año"}, 5: {"status": "error"}}
    assert store.load("csv-1") == store.read() == expected


def test_another_csv_reuses_nothing(store):
    store.start("csv-1", {0: {"status": "ok"}})
    assert store.load("csv-2") == {}
    store.start("csv-2", {})
    assert store.read() == {}


def test_output_of_the_node_is_recognized(store):
    store.start("entrada", {0: {"status": "ok"}})
    store.mark_output("salida")
    assert store.load("salida") == store.load("entrada") == {0: {"status": "ok"}}


def test_missing_file(store):
    assert store.load("x") == store.read() == {}


@pytest.mark.parametrize("tail", ['{"row": 1, "sta', "[1, 2]\n", "\x00\x01\n"])
def test_unreadable_tail_keeps_the_previous_rows(store, tail, caplog):
    """Una escritura cortada deja la última línea a medias: esa fila se vuelve a consultar."""
    store.start("csv-1", {0: {"status": "ok"}})
    with open(store.path, "a", encoding="utf-8") as fh:
        fh.write(tail)
    assert store.load("csv-1") == {0: {"status": "ok"}}
    assert "ilegible" in caplog.text


def test_unreadable_file_is_ignored(store):
    with open(store.path, "wb") as fh:
        fh.write(b"\xff\xfe\x00basura")
    assert store.load("csv-1") == {}
