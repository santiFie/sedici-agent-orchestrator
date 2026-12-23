"""
Tests de `packages/bulk_import/nodes/dedup_input_rules.py`: la réplica de la validación del Deduplicador.

Los casos y los errores esperados salen de las pruebas contra el backend real
(`docs/manejo_errores/analisis_errores_deduplicador_csv_reales.md`, §1 y §4).
"""

from __future__ import annotations

import pytest

from packages.bulk_import.nodes.dedup_input_rules import (
    FIELD_LIMIT,
    SAFE_CELL_LIMIT,
    backend_row_errors,
    clean_cell,
    has_valid_author,
    is_missing,
    normalize_authors,
    validate_file,
    validate_text,
)

_HEADER = "id,title,author,date,type"
_OK = "1,Titulo,\"Perez, Juan\",2020,Articulo"


def _csv(*rows: str, header: str = _HEADER) -> str:
    return "\n".join([header, *rows]) + "\n"


# ---------------------------------------------------------------------------
# Autores
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, valid", [
    ("Perez, Juan", True),
    ("Perez, Juan|Gomez, Ana", True),
    ("de la", False),               # E5 real: solo stop words
    ("De La", False),               # el backend pasa a minúsculas antes
    ("Dé Lá", False),               # unidecode quita los acentos: también son stop words
    ("||", False),                  # E5 real: solo separadores
    ("<b></b>", False),             # el HTML se borra
    ("", False),
    ("Universidad de la Plata", True),
    ("Perez::authority-id", True),
    ("::authority-id", False),      # solo información de autoridad (más estricta que el backend)
    ("😀", False),                  # unidecode lo vacía
    ("李", True),
])
def test_has_valid_author(raw, valid):
    assert has_valid_author(raw) is valid


def test_normalize_authors_matches_backend_split():
    assert normalize_authors("Perez, Juan | Gomez::x|") == ["perez, juan", "gomez"]


# ---------------------------------------------------------------------------
# Celdas y filas
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, missing", [
    ("", True), ("   ", True), (None, True), ("nan", True), ("None", True), ("NULL", True),
    ("x", False), ("0", False),
])
def test_is_missing(value, missing):
    assert is_missing(value) is missing


def test_clean_cell_replaces_line_breakers_and_truncates():
    text = "a b\x0cc\nd\re\x85f"
    assert clean_cell(text) == "a b c d e f"
    assert len(clean_cell("x" * (SAFE_CELL_LIMIT + 10))) == SAFE_CELL_LIMIT
    assert clean_cell(None) == ""


def test_backend_row_errors_order_and_author_normalization():
    row = {"id": "", "title": "t", "author": "de la", "date": "", "type": "x"}
    assert backend_row_errors(row) == ["date", "id", "author"]


# ---------------------------------------------------------------------------
# Archivos (E1–E7)
# ---------------------------------------------------------------------------

def test_valid_file_has_no_violations():
    assert validate_text(_csv(_OK, _OK), "csv_file2") == []


@pytest.mark.parametrize("text, code", [
    ("", "E1"),
    ("   \n", "E1"),
    ("id,title,author,date\n1,t,a,2020\n", "E3"),
    ("id;title;author;date;type\n1;t;a;2020;x\n", "E3"),   # genérico separado por ';'
    (_HEADER + "\n", "E6"),
])
def test_file_level_errors(text, code):
    violations = validate_text(text, "csv_file2")
    assert [v.code for v in violations] == [code]


def test_collects_every_row_error():
    text = _csv(_OK, "2,,a,2020,x", "3,t,de la,2020,x", "4,t,a,,x")
    violations = validate_text(text, "csv_file2")
    assert [(v.code, v.row, v.field) for v in violations] == [
        ("E4", 2, "title"), ("E5", 3, "author"), ("E4", 4, "date"),
    ]
    assert violations[0].message == "En csv_file2 (fila 2): el campo obligatorio 'title' no puede estar vacío."


def test_unquoted_unicode_line_separator_breaks_the_row():
    """
    Igual que el backend: `splitlines` parte la fila y aparecen errores en una
    fila y un campo falsos. Es lo que pasa con un CSV escrito por pandas, que no
    pone comillas a una celda con `\\u2028`.
    """
    text = _csv(_OK, "2,Titulo,Perez Juan,2020,x")
    violations = validate_text(text, "csv_file2")
    assert ("E4", 2, "date") in [(v.code, v.row, v.field) for v in violations]


def test_quoted_unicode_line_separator_is_accepted():
    assert validate_text(_csv(_OK, '2,"Titulo partido",a,2020,x')) == []


def test_newline_inside_quotes_is_accepted():
    assert validate_text(_csv(_OK, '2,"Titulo\npartido",a,2020,x')) == []


def test_oversized_cell_is_e7_even_if_the_global_limit_was_raised():
    text = _csv(_OK, f"2,{'x' * (FIELD_LIMIT + 1)},a,2020,x")
    violations = validate_text(text)
    assert violations[-1].code == "E7"


def test_validate_file_decodes_bom_and_latin1(tmp_path):
    bom = tmp_path / "bom.csv"
    bom.write_bytes(b"\xef\xbb\xbf" + _csv(_OK).encode("utf-8"))
    assert validate_file(str(bom)) == []

    latin = tmp_path / "latin.csv"
    latin.write_bytes(_csv("1,Título,Pérez,2020,x").encode("latin-1"))
    assert validate_file(str(latin)) == []
