"""
Tests de `read_csv_text` (`packages/transforms/csv_text.py`), la lectura que comparten el generador de
SAF y `MetadataCorrections`. Los casos de punta a punta están en los tests de cada uno.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from packages.transforms.csv_text import read_csv_text
from packages.transforms.errors import CsvReadError


def _write(path: Path, content: str) -> Path:
    path.write_bytes(content.encode("utf-8"))
    return path


def test_values_are_literal_and_short_rows_are_completed(tmp_path: Path):
    path = _write(tmp_path / "a.csv", "\ufeffa,b,c\r\n007,NA,true\r\n\r\n  \r\n2024\r\n")
    assert read_csv_text(path) == (["a", "b", "c"], [["007", "NA", "true"], ["2024", "", ""]])


def test_quoted_empty_cell_is_a_row(tmp_path: Path):
    assert read_csv_text(_write(tmp_path / "a.csv", 'a\n""\nx\n')) == (["a"], [[""], ["x"]])


def test_line_breaks_inside_a_cell(tmp_path: Path):
    assert read_csv_text(_write(tmp_path / "a.csv", 'a\n"x\r\ny"\n'))[1] == [["x\ny"]]


def test_header_without_rows(tmp_path: Path):
    assert read_csv_text(_write(tmp_path / "a.csv", "a,b\n")) == (["a", "b"], [])


@pytest.mark.parametrize("content, message", [("", "vacío"), ("a\n1,2\n", "fila 1 .*línea 2")])
def test_unreadable_csv_names_the_file(tmp_path: Path, content: str, message: str):
    path = _write(tmp_path / "a.csv", content)
    with pytest.raises(CsvReadError, match=message) as error:
        read_csv_text(path)
    assert error.value.path == str(path)
