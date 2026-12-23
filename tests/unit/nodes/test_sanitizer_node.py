"""
Tests unitarios del nodo PreDedupSanitizer.

Cubren las reglas de fecha y tipo, la clave de fila, la cuarentena, los errores
de esquema y las copias para el Deduplicador. Los casos salen de las pruebas con
CSVs reales y casos borde de
`docs/manejo_errores/analisis_errores_deduplicador_csv_reales.md` (§3 y §4).

Cada ejecución del nodo verifica además las invariantes del plan:
  - las copias para el Deduplicador pasan la validación del backend;
  - el CSV fuente original no cambia;
  - ninguna corrección queda con `row_id` "nan" ni inventa "Desconocido";
  - `pending_to_review.csv` conserva las filas que ya tenía.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import pytest

from packages.bulk_import.nodes.dedup_input_rules import validate_file
from packages.bulk_import.nodes.sanitizer_node import (
    SourceMisalignedError,
    assign_row_keys,
    clean_date_value,
    infer_missing_date,
    infer_missing_type,
    pre_dedup_sanitizer,
    quarantine_reasons,
)

# ---------------------------------------------------------------------------
# Reglas puras
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_val, expected_clean, expected_modified",
    [
        # Ya canónicas
        ("1999", "1999", False),
        ("2024-05", "2024-05", False),
        ("2024-05-12", "2024-05-12", False),
        (" 2001 ", "2001", True),
        # Mes inequívoco
        ("1999, June", "1999-06", True),
        ("June 1999", "1999-06", True),
        ("2004, Junio", "2004-06", True),
        ("Junio 2004", "2004-06", True),
        ("2021-May", "2021-05", True),           # DOAJ
        ("25 June 1999", "1999-06", True),
        ("5 de mayo de 2020", "2020-05", True),
        ("June 25, 1999", "1999-06", True),
        # Rangos de meses → año
        ("June-July 1999", "1999", True),
        ("1999, June-July", "1999", True),
        ("ene.-mar. 2026", "2026", True),        # antes daba 2026-03
        # Año con puntuación
        ("1999.", "1999", True),
        ("[1999]", "1999", True),
        # Sin fecha → vacía (cuarentena)
        ("-", "", True),
        ("s/f", "", True),
        ("n.d.", "", True),
        ("Sin fecha", "", True),
        # Ambiguos o con otras palabras → intactos (el backend los acepta)
        ("Mar del Plata, 2010", "Mar del Plata, 2010", False),   # antes daba 2010-03
        ("1991 / 1993", "1991 / 1993", False),                   # antes daba 1991
        ("2020-2021", "2020-2021", False),
        ("1800s", "1800s", False),
        ("", "", False),
        (None, "", False),
    ],
)
def test_clean_date_value(raw_val, expected_clean, expected_modified):
    assert clean_date_value(raw_val) == (expected_clean, expected_modified)


@pytest.mark.parametrize("row, expected", [
    ({"citation": "Revista UNLP, Año 2018, No 3"}, ("2018", True)),
    ({"citation": "Rev. 2018; actualizada 2020"}, ("", False)),          # dos años: ambiguo
    ({"title": "La crisis de 1930 en Argentina"}, ("", False)),          # nunca desde el título
    ({"description": "Estudio socioeconómico 1995"}, ("", False)),
    ({"citation": "nan"}, ("", False)),
])
def test_infer_missing_date_only_from_citation(row, expected):
    assert infer_missing_date(row) == expected


@pytest.mark.parametrize("row, expected", [
    ({"type": "Articulo"}, ("Articulo", False)),
    ({"type": "nan", "issn": "1234-5678"}, ("Articulo", True)),
    ({"type": "", "citation": "Revista Científica Vol. 4"}, ("Articulo", True)),
    ({"type": "", "citation": "Cardiovasc Res. 2025 Nov 22;121(14):2210-2225."}, ("Articulo", True)),  # PubMed
    ({"type": "", "citation": "Numerical Methods book"}, ("", False)),     # antes: "num" → Articulo
    ({"type": "", "isbn": "978-987-1234-56-7"}, ("Libro", True)),
    ({"type": "", "issn": "0302-9743", "title": "Lecture Notes in Computer Science 12"}, ("", False)),
    ({"type": "", "title": "Tesis Doctoral sobre Antigravity"}, ("Tesis", True)),
    ({"type": "", "title": "Texto general"}, ("", False)),
])
def test_infer_missing_type(row, expected):
    assert infer_missing_type(row) == expected


def test_assign_row_keys_keeps_unique_ids_and_never_collides():
    ids = pd.Series(["10.1/a", "", "dup", "dup", "nan", "item_2"])
    assert assign_row_keys(ids) == ["10.1/a", "item_2_2", "item_3", "item_4", "item_5", "item_2"]


@pytest.mark.parametrize("row, reasons", [
    ({"title": "t", "author": "Perez", "date": "2020", "type": "x"}, []),
    ({"title": "", "author": "Perez", "date": "2020", "type": "x"}, ["title"]),
    ({"title": "t", "author": "de la", "date": "2020", "type": "x"}, ["author"]),
    ({"title": "t", "author": "||", "date": "-", "type": "nan"}, ["author", "date", "type"]),
])
def test_quarantine_reasons(row, reasons):
    assert quarantine_reasons(row) == reasons


# ---------------------------------------------------------------------------
# Nodo
# ---------------------------------------------------------------------------

_SEDICI_OK = [
    {"id": "s1", "title": "Otro trabajo", "author": "Lopez, M.", "date": "2019", "type": "Articulo"},
    {"id": "s2", "title": "Un libro", "author": "Diaz, R.", "date": "2010", "type": "Libro"},
]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup(
    tmp_path: Path,
    generic: list[dict[str, Any]],
    source: Optional[list[dict[str, Any]]] = None,
    sedici: Optional[list[dict[str, Any]]] = None,
    pending: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Arma el workspace y el estado mínimo del nodo. Por defecto la fuente es una copia del genérico."""
    gen_csv = tmp_path / "generic_source.csv"
    src_csv = tmp_path / "source.csv"
    sed_csv = tmp_path / "generic_sedici.csv"
    pd.DataFrame(generic).to_csv(gen_csv, index=False)
    pd.DataFrame(source if source is not None else generic).to_csv(src_csv, index=False)
    pd.DataFrame(sedici if sedici is not None else _SEDICI_OK).to_csv(sed_csv, index=False)
    state: dict[str, Any] = {
        "workspace_dir": str(tmp_path),
        "source_csv_path": str(src_csv),
        "generic_source_csv_path": str(gen_csv),
        "generic_sedici_csv_path": str(sed_csv),
        "applied_corrections": [],
    }
    if pending is not None:
        pending_csv = tmp_path / "pending_to_review.csv"
        pd.DataFrame(pending).to_csv(pending_csv, index=False)
        state["pending_to_review_csv_path"] = str(pending_csv)
    return state


def _run(state: dict[str, Any]) -> dict[str, Any]:
    """Corre el nodo y verifica las invariantes del plan."""
    src = Path(state["source_csv_path"])
    src_hash = _sha(src)
    pending_before = None
    if state.get("pending_to_review_csv_path"):
        pending_before = pd.read_csv(state["pending_to_review_csv_path"], dtype=str, keep_default_na=False)

    result = pre_dedup_sanitizer(state)

    assert _sha(src) == src_hash, "el CSV fuente original no se escribe"
    for corr in result.get("applied_corrections", []):
        assert corr["row_id"] not in ("", "nan", "None")
        assert corr["cleaned"] != "Desconocido"
    if "dedup_source_csv_path" in result:
        assert validate_file(result["dedup_source_csv_path"], "csv_file2") == []
    if "dedup_sedici_csv_path" in result:
        assert validate_file(result["dedup_sedici_csv_path"], "csv_file1") == []
    if pending_before is not None:
        after = pd.read_csv(state["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
        assert len(after) >= len(pending_before)
        assert list(after.iloc[: len(pending_before)]["id"]) == list(pending_before["id"])
    return result


def _row(**overrides: Any) -> dict[str, Any]:
    base = {"id": "x", "title": "Un titulo", "author": "Perez, Juan", "date": "2020", "type": "Articulo",
            "doi": "", "citation": ""}
    return {**base, **overrides}


def _error(result: dict[str, Any]) -> dict[str, Any]:
    """Code y context del error fatal reportado (queda como causa de la finalización)."""
    termination = result["termination"]
    assert termination["kind"] == "fatal"
    cause = termination["cause"]
    return {"code": cause.code, **cause.context}


def test_doaj_like_batch(tmp_path: Path):
    """DOAJ: doi→id con DOIs vacíos, fechas `2021-May` y `-`, un autor vacío."""
    generic = [
        _row(id="10.1/a", doi="10.1/a", date="2021-May"),
        _row(id="", doi="", date="2021-May"),
        _row(id="", doi="", date="-"),
        _row(id="10.1/d", doi="10.1/d", author=""),
    ]
    state = _setup(tmp_path, generic)
    result = _run(state)

    assert "termination" not in result
    sanitized = pd.read_csv(result["sanitized_source_csv_path"], dtype=str, keep_default_na=False)
    key_col = result["dedup_row_id_column"]
    assert key_col == "dedup_row_id"
    assert list(sanitized[key_col]) == ["10.1/a", "item_2"]
    assert list(sanitized["doi"]) == ["10.1/a", ""], "nunca se escribe una clave en la columna de DOI"

    corrections = result["applied_corrections"]
    assert [(c["row_id"], c["column"], c["cleaned"]) for c in corrections] == [
        ("10.1/a", "date", "2021-05"), ("item_2", "date", "2021-05"),
    ]

    pending = pd.read_csv(result["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["quarantine_reason"]) == ["Sin fecha", "Sin autor válido"]

    generic_after = pd.read_csv(result["generic_source_csv_path"], dtype=str, keep_default_na=False)
    assert list(generic_after["id"]) == ["10.1/a", "item_2"]
    dedup = pd.read_csv(result["dedup_source_csv_path"], dtype=str, keep_default_na=False)
    assert "citation" not in dedup.columns, "la copia solo lleva las columnas del Deduplicador"


@pytest.mark.parametrize("bad, reason", [
    ({"title": ""}, "Sin título"),
    ({"author": "de la"}, "Sin autor válido"),
    ({"author": "||"}, "Sin autor válido"),
    ({"date": "s/f"}, "Sin fecha"),
    ({"type": "nan"}, "Sin tipo documental"),
])
def test_invalid_rows_go_to_quarantine(tmp_path: Path, bad, reason):
    generic = [_row(id="1"), _row(id="2", **bad), _row(id="3")]
    result = _run(_setup(tmp_path, generic))
    pending = pd.read_csv(result["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["dedup_row_id"]) == ["2"]
    assert list(pending["quarantine_reason"]) == [reason]


@pytest.mark.parametrize("cell", [
    "Perez\u2028Juan",           # separador de línea Unicode
    "Perez\x0cJuan",              # salto de página (texto extraído de PDF)
    "x" * 140_000,                # celda más larga que el límite de `csv`
])
def test_dedup_copy_is_cleaned_but_metadata_is_not(tmp_path: Path, cell):
    generic = [_row(id="1"), _row(id="2", author=cell)]
    state = _setup(tmp_path, generic)
    result = _run(state)
    assert "termination" not in result
    sanitized = pd.read_csv(result["sanitized_source_csv_path"], dtype=str, keep_default_na=False)
    assert sanitized.loc[1, "author"] == cell, "los metadatos que se importan no cambian"


def test_ambiguous_dates_are_left_alone(tmp_path: Path):
    generic = [_row(id="1", date="Mar del Plata, 2010"), _row(id="2", date="1991 / 1993")]
    result = _run(_setup(tmp_path, generic))
    assert result["applied_corrections"] == []


def test_date_is_not_inferred_from_title(tmp_path: Path):
    generic = [_row(id="1"), _row(id="2", date="", title="La crisis de 1930 en Argentina")]
    result = _run(_setup(tmp_path, generic))
    pending = pd.read_csv(result["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["quarantine_reason"]) == ["Sin fecha"]


def test_pubmed_type_inferred_from_citation(tmp_path: Path):
    """PubMed: el genérico no tiene `type`; la cita de revista alcanza para inferirlo."""
    generic = [
        {"id": "1", "title": "A", "author": "Perez J", "date": "2025",
         "citation": "Cardiovasc Res. 2025 Nov 22;121(14):2210-2225."},
        {"id": "2", "title": "B", "author": "Gomez A", "date": "2024",
         "citation": "Nature. 2024 Jan 3;625(7993):100-110."},
    ]
    result = _run(_setup(tmp_path, generic))
    assert "termination" not in result
    assert [c["cleaned"] for c in result["applied_corrections"]] == ["Articulo", "Articulo"]


def test_whole_batch_without_type_is_a_schema_error(tmp_path: Path):
    """Springer con el config del repo: ninguna fila tiene `type` → no es un lote vacío."""
    generic = [{"title": "A", "author": "Perez", "date": "2020"}, {"title": "B", "author": "Gomez", "date": "2021"}]
    error = _error(_run(_setup(tmp_path, generic)))
    assert error["code"] == "SANITIZER_SCHEMA_INCOMPLETE"
    assert (error["reason"], error["missing_columns"]) == ("column_unusable", ["type"])


@pytest.mark.parametrize("columns", [
    ["id", "title", "date", "type"],                 # Unpaywall sin author
    ["id", "author", "date", "type"],                # sin title
])
def test_missing_required_columns_is_a_schema_error(tmp_path: Path, columns):
    generic = [{column: "v" for column in columns}]
    error = _error(_run(_setup(tmp_path, generic)))
    assert error["code"] == "SANITIZER_SCHEMA_INCOMPLETE"
    assert error["reason"] == "missing_columns"


def test_semicolon_generic_is_diagnosed_not_quarantined(tmp_path: Path):
    gen_csv = tmp_path / "generic_source.csv"
    state = _setup(tmp_path, [_row(id="1")])
    gen_csv.write_text("id;title;author;date;type\n1;t;a;2020;x\n", encoding="utf-8")
    Path(state["source_csv_path"]).write_text("id;title\n1;t\n", encoding="utf-8")
    error = _error(_run(state))
    assert error["code"] == "SANITIZER_SCHEMA_INCOMPLETE"
    assert error["columns_found"] == ["id;title;author;date;type"]
    assert not (tmp_path / "pending_to_review.csv").exists()


def test_header_only_is_an_empty_batch(tmp_path: Path):
    state = _setup(tmp_path, [_row(id="1")])
    Path(state["generic_source_csv_path"]).write_text("id,title,author,date,type\n", encoding="utf-8")
    result = _run(state)
    assert (result["termination"]["kind"], result["termination"]["code"]) == ("empty_batch", "EMPTY_BATCH")


def test_mixed_quarantine_of_whole_batch_is_an_empty_batch(tmp_path: Path):
    generic = [_row(id="1", date=""), _row(id="2", title="")]
    result = _run(_setup(tmp_path, generic))
    assert result["termination"]["kind"] == "empty_batch"
    pending = pd.read_csv(result["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert len(pending) == 2


def test_pending_rows_from_curation_are_kept(tmp_path: Path):
    previous = [{"id": "c1", "title": "De la curación", "curation_reason": "sin_datos"}]
    generic = [_row(id="1"), _row(id="2", date="")]
    result = _run(_setup(tmp_path, generic, pending=previous))
    pending = pd.read_csv(result["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["id"]) == ["c1", "2"]
    assert list(pending["curation_reason"]) == ["sin_datos", ""]


def test_misaligned_source_breaks_the_run(tmp_path: Path):
    """D17 de H6: es un bug de un nodo anterior, no un error que el operador pueda corregir (nivel 3)."""
    generic = [_row(id="1"), _row(id="2")]
    with pytest.raises(SourceMisalignedError, match="2.*1|1.*2"):
        _run(_setup(tmp_path, generic, source=[_row(id="1")]))


def test_unreadable_source_is_an_error(tmp_path: Path):
    state = _setup(tmp_path, [_row(id="1")])
    Path(state["source_csv_path"]).write_text('id,title\n1,"sin cerrar\n', encoding="utf-8")
    error = _error(pre_dedup_sanitizer(state))
    assert error["code"] == "SANITIZER_INPUT_UNREADABLE"


def test_row_key_column_does_not_collide(tmp_path: Path):
    source = [{**_row(id="1"), "dedup_row_id": "ya existe"}, {**_row(id="2"), "dedup_row_id": "otra"}]
    result = _run(_setup(tmp_path, [_row(id="1"), _row(id="2")], source=source))
    assert result["dedup_row_id_column"] == "dedup_row_id_2"


def test_sedici_copy_gets_placeholders(tmp_path: Path):
    """`sedici_input.csv`: un ítem de SEDICI sin autor hacía fallar todo el lote."""
    sedici = [*_SEDICI_OK, {"id": "", "title": "Documento institucional", "author": "", "date": "", "type": ""}]
    state = _setup(tmp_path, [_row(id="1")], sedici=sedici)
    result = _run(state)
    copy = pd.read_csv(result["dedup_sedici_csv_path"], dtype=str, keep_default_na=False)
    assert copy.iloc[-1].to_dict() == {
        "id": "sedici_row_3", "title": "Documento institucional", "author": "sin dato",
        "date": "s/f", "type": "desconocido",
    }
    assert result["applied_corrections"] == [], "los placeholders de SEDICI no son correcciones"


def test_sedici_without_title_column_is_a_schema_error(tmp_path: Path):
    state = _setup(tmp_path, [_row(id="1")], sedici=[{"id": "s1", "author": "a", "date": "2020", "type": "x"}])
    error = _error(_run(state))
    assert (error["code"], error["file"]) == ("SANITIZER_SCHEMA_INCOMPLETE", "sedici")


def test_preflight_catches_a_rule_the_sanitizer_missed(tmp_path: Path, monkeypatch):
    """Si el sanitizer y el backend se desincronizan, el error aparece antes de llamar al servicio."""
    import packages.bulk_import.nodes.sanitizer_node as node

    monkeypatch.setattr(node, "quarantine_reasons", lambda row: [])
    error = _error(_run(_setup(tmp_path, [_row(id="1"), _row(id="2", title="")])))
    assert error["code"] == "SANITIZER_PREFLIGHT_FAILED"
    assert error["violations"][0]["field"] == "title"


def test_works_without_source_or_sedici(tmp_path: Path):
    """`run_pipeline_until_step` y otros tests llaman al nodo solo con el genérico."""
    gen_csv = tmp_path / "generic_source.csv"
    pd.DataFrame([_row(id="1", date="1999, June")]).to_csv(gen_csv, index=False)
    result = pre_dedup_sanitizer({"workspace_dir": str(tmp_path), "generic_source_csv_path": str(gen_csv)})
    assert result["applied_corrections"][0]["cleaned"] == "1999-06"
    assert "sanitized_source_csv_path" not in result
    assert validate_file(result["dedup_source_csv_path"], "csv_file2") == []


def test_running_twice_from_the_same_state_gives_the_same_result(tmp_path: Path):
    """
    Qué verifica: repetir el nodo con el mismo estado produce los mismos archivos y no duplica la cuarentena.
    Por qué importa: LangGraph repite el nodo si el proceso muere antes del checkpoint (H7). Antes se recortaba
    `generic_source.csv` en el lugar y la segunda corrida fallaba por la cantidad de filas.
    """
    generic = [_row(id="1", date="2021-May"), _row(id="2", title=""), _row(id="", date="s/f"), _row(id="4")]
    state = _setup(tmp_path, generic, pending=[{"id": "previa", "title": "De la curación"}])

    def snapshot() -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    first, files = _run(state), snapshot()
    second = _run(state)

    assert second == first and "termination" not in second
    assert snapshot() == files
    pending = pd.read_csv(first["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["dedup_row_id"]) == ["", "2", "item_3"]


def test_second_batch_in_the_same_workspace_keeps_its_quarantine(tmp_path: Path):
    """
    Qué verifica: otro lote del mismo thread conserva sus filas en cuarentena aunque repita claves, y no pisa su entrada.
    Por qué importa: los ids autoincrementales se repiten entre lotes; comparar solo la clave perdía ítems en silencio.
    """
    first = _run(_setup(tmp_path, [_row(id="1"), _row(id="2", title="")]))

    rows = [_row(id="1"), _row(id="2", title="Del segundo lote", author="")]
    state = {**_setup(tmp_path, rows), **first, "applied_corrections": []}
    generic_input = Path(state["generic_source_csv_path"])
    pd.DataFrame(rows).to_csv(generic_input, index=False)
    before = _sha(generic_input)
    second = _run(state)

    assert _sha(generic_input) == before
    assert second["generic_source_csv_path"] != str(generic_input)
    pending = pd.read_csv(second["pending_to_review_csv_path"], dtype=str, keep_default_na=False)
    assert list(pending["title"]) == ["", "Del segundo lote"]
