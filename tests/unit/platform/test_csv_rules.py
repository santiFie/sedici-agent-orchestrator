"""Reglas compartidas de CSV de entrada (packages/csv_rules, N2)."""

from __future__ import annotations

from pathlib import Path

from packages.csv_rules import check_repository_csv, check_source_csv


def _write(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_source_csv_needs_title_or_doi(tmp_path: Path):
    assert check_source_csv(_write(tmp_path, "a.csv", "Title,author\nUn título,Pérez\n")) == []
    assert check_source_csv(_write(tmp_path, "b.csv", "doi\n10.1/x\n")) == []
    errors = check_source_csv(_write(tmp_path, "c.csv", "author,date\nPérez,2020\n"))
    assert errors and "título ni de DOI" in errors[0]


def test_empty_or_headerless_files_are_rejected(tmp_path: Path):
    assert "vacío" in check_source_csv(_write(tmp_path, "e.csv", ""))[0]
    assert "filas de datos" in check_source_csv(_write(tmp_path, "f.csv", "title\n"))[0]
    assert "no existe" in check_source_csv(str(tmp_path / "nada.csv"))[0]


def test_repository_csv_needs_sedici_title_and_id(tmp_path: Path):
    ok = _write(tmp_path, "r.csv", "dc.title[es],dc.identifier.uri\nT,http://x\n")
    assert check_repository_csv(ok) == []
    errors = check_repository_csv(_write(tmp_path, "s.csv", "title,author\nT,A\n"))
    assert len(errors) == 1 and "identificador SEDICI" in errors[0]


def test_non_utf8_file_is_reported(tmp_path: Path):
    path = tmp_path / "latin.csv"
    path.write_bytes("título\nañ\n".encode("latin-1"))
    assert "UTF-8" in check_source_csv(str(path))[0]
