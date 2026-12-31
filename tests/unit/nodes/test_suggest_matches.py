"""
Tests de `SuggestMatches` y de lo que recibe el revisor (spec 019, D2–D4).

La regla que protegen: lo que devuelve `/resolve` puede ser de otra obra, aunque dé `MATCHED`. Llega a
`pending_to_review.csv` como `sugerencia_*` y a ningún otro lado.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node, suggest_matches_node
from packages.bulk_import.nodes.reconciliation_node import metadata_reconciliation
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer
from packages.bulk_import.nodes.validation_node import validate_input_csvs_node
from packages.clients.errors import ServiceUnavailable
from packages.csv_rules import is_review_column
from tests.fixtures.fake_aira import FakeAira, candidate

COLUMNS = ["id", "title", "author", "date", "type", "doi", "isbn", "issn", "citation"]
COMPLETE = {"title": "Completa", "author": "Pérez, J.", "date": "2020", "type": "Articulo"}


@pytest.fixture
def aira():
    fake = FakeAira()
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", fake.client):
        yield fake


class Lot:
    """Un lote en un workspace: la fuente ya está en formato genérico, como dejaría un crosswalk directo."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.state: dict = {"enrichment_enabled": True, "workspace_dir": str(workspace)}

    def load(self, *rows: dict[str, str]) -> "Lot":
        for key, name in (("source_csv_path", "source.csv"), ("generic_source_csv_path", "generic.csv")):
            path = self.workspace / name
            pd.DataFrame(rows, columns=COLUMNS).fillna("").to_csv(path, index=False)
            self.state[key] = str(path)
        return self

    async def search(self) -> dict:
        self.state |= await enrich_metadata_node(self.state)
        self.state |= await suggest_matches_node(self.state)
        return self.state["suggestion_stats"]

    def sanitize(self) -> dict[str, dict[str, str]]:
        """Corre el sanitizer y devuelve la cuarentena por `id`, solo con las celdas que tienen valor."""
        self.state |= pre_dedup_sanitizer(self.state)
        path = self.state.get("pending_to_review_csv_path")
        rows = _read(path).to_dict("records") if path else []
        return {row["id"]: {key: value for key, value in row.items() if value} for row in rows}


def _read(path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


@pytest.fixture
def lot(tmp_path):
    return Lot(tmp_path)


def _matched(**values) -> dict:
    match = candidate(**values)
    return {"status": "MATCHED", "match": match, "candidates": [match]}


# ---------------------------------------------------------------------------
# Barrera de confianza
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_match_is_never_written_as_metadata(aira, lot):
    aira.resolved = {"Sin fecha": _matched(
        doi="10.9/SUGERIDO", isbn="978-SUGERIDO", title="Título SUGERIDO", authors=["Autor SUGERIDO"], year=1987,
        journal="Revista SUGERIDA", type="article",
    )}
    lot.load({"id": "a", **COMPLETE}, {"id": "b", "title": "Sin fecha", "author": "Gómez, A.", "type": "Articulo"})
    before = Path(lot.state["generic_source_csv_path"]).read_bytes()

    assert await lot.search() == {"searched": 1, "matched": 1, "ambiguous": 0, "not_found": 0, "errors": 0}
    assert Path(lot.state["generic_source_csv_path"]).read_bytes() == before

    pending = lot.sanitize()
    assert pending["b"]["sugerencia_doi"] == "10.9/SUGERIDO"
    (lot.workspace / "dedup.csv").write_text("id_document1,id_document2,similarity\n", encoding="utf-8")
    lot.state |= {
        "dedup_output_csv_path": str(lot.workspace / "dedup.csv"),
        "reconciled_csv_path": str(lot.workspace / "reconciled.csv"),
    }
    lot.state |= metadata_reconciliation(lot.state)
    assert list(_read(lot.state["reconciled_csv_path"])["title"]) == ["Completa"]

    holders = {path.name for path in lot.workspace.iterdir() if "SUGERID" in path.read_text(encoding="utf-8")}
    assert holders == {"enrichment_suggestions.jsonl", "pending_to_review.csv"}


@pytest.mark.asyncio
async def test_each_node_uses_its_own_endpoint(aira, lot):
    lot.load({"id": "a", **COMPLETE, "doi": "D1"}, {"id": "b", "title": "Sin fecha", "author": "A", "type": "Articulo"})
    lot.state |= await enrich_metadata_node(lot.state)
    assert (aira.queries, aira.resolve_calls) == (["D1"], [])
    aira.enrich_calls.clear()
    await suggest_matches_node(lot.state)
    assert (aira.enrich_calls, aira.searched) == ([], ["Sin fecha"])


# ---------------------------------------------------------------------------
# Qué pasa con cada fila (tabla del plan)
# ---------------------------------------------------------------------------

_NO_DATE = {key: value for key, value in COMPLETE.items() if key != "date"}


@pytest.mark.asyncio
@pytest.mark.parametrize("row, works, enriched, searched, quarantined", [
    ({**COMPLETE, "doi": "D"}, {"D": {"journal": "Revista"}}, True, False, False),
    ({**_NO_DATE, "doi": "D"}, {"D": {"year": 2020}}, True, False, False),
    ({**_NO_DATE, "doi": "D"}, {"D": {"journal": "Revista"}}, True, False, True),
    ({**_NO_DATE, "isbn": "I"}, {"I": {"title": "Completa", "journal": "Revista"}}, True, False, True),
    ({**_NO_DATE, "doi": "D"}, {}, True, True, True),
    ({**_NO_DATE, "doi": "D"}, {"D": {"status": "ERROR"}}, True, True, True),
    ({**_NO_DATE, "isbn": "I"}, {"I": {"title": "Otra obra distinta", "year": 2020}}, True, True, True),
    (COMPLETE, {}, False, False, False),
    (_NO_DATE, {}, False, True, True),
], ids=[
    "con DOI, completa", "con DOI, AIRA trae lo que falta", "con DOI, aún falta algo", "con ISBN, aún falta algo",
    "DOI desconocido", "DOI con error", "ISBN de otra obra", "sin identificador, completa",
    "sin identificador, incompleta",
])
async def test_what_happens_to_each_row(aira, lot, row, works, enriched, searched, quarantined):
    aira.works = works
    # La segunda fila evita que a todo el lote le falte la misma columna
    lot.load({"id": "x", **row}, {"id": "ok", **COMPLETE})
    await lot.search()
    pending = lot.sanitize()
    assert (bool(aira.queries), aira.searched) == (enriched, ["Completa"] if searched else [])
    assert set(pending) == ({"x"} if quarantined else set())
    assert "termination" not in lot.state


@pytest.mark.asyncio
async def test_searches_exactly_the_rows_that_go_to_quarantine(aira, lot):
    """Incluye las correcciones del sanitizer: una fecha en la cita o un tipo deducible salvan a la fila."""
    base = {"author": "A", "date": "2020", "type": "Articulo"}
    lot.load(
        {"id": "1", **base, "title": "Fecha en la cita", "date": "", "citation": "Revista 12(3), 2019"},
        {"id": "2", **base, "title": "Tipo por ISSN", "type": "", "issn": "1234-5678"},
        {"id": "3", **base, "title": "Fecha s/f", "date": "s/f"},
        {"id": "4", **base, "title": "Autor inválido", "author": "||"},
        {"id": "5", **base, "title": "Sin tipo", "type": ""},
        {"id": "6", **base, "title": ""},
        {"id": "7", **base, "title": "NA"},
    )
    await lot.search()
    assert set(lot.sanitize()) == {"3", "4", "5", "6"}
    assert aira.searched == ["Fecha s/f", "Autor inválido", "Sin tipo"]  # la 6 no tiene título para buscar


@pytest.mark.asyncio
@pytest.mark.parametrize("document_type", ["Proyecto de investigación", "Informe técnico", "Memoria", "project", "Report"])
async def test_types_with_repeated_titles_are_not_searched(aira, lot, document_type):
    lot.load({"id": "x", "title": "Informe anual", "author": "A", "type": document_type}, {"id": "ok", **COMPLETE})
    assert (await lot.search())["searched"] == 0
    assert aira.resolve_calls == []
    assert lot.sanitize()["x"]["sugerencia_estado"] == "not_searched"


@pytest.mark.asyncio
async def test_a_crosswalk_problem_is_not_searched(aira, lot):
    """A todas les falta el autor: buscar el lote entero gastaría el cupo, y el sanitizer lo corta igual."""
    lot.load(*({"id": str(i), "title": f"T{i}", "date": "2020", "type": "Articulo"} for i in range(3)))
    assert (await lot.search())["searched"] == 0
    assert aira.resolve_calls == []
    lot.sanitize()
    assert lot.state["termination"]["cause"].code == "SANITIZER_SCHEMA_INCOMPLETE"


@pytest.mark.asyncio
async def test_what_is_sent_to_the_search(aira, lot):
    lot.load(
        {"id": "x", "title": " T ", "author": "Pérez, J.::auth1 || Gómez, A. ||", "date": "Mar del Plata, 2010"},
        {"id": "ok", **COMPLETE},
    )
    await lot.search()
    ((item,),) = aira.resolve_calls
    assert (item["title"], item["authors"], item["year"]) == ("T", ["Pérez, J.", "Gómez, A."], 2010)


# ---------------------------------------------------------------------------
# Lo que ve el revisor
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_quarantine_shows_what_was_confirmed(aira, lot):
    """Antes se perdía: una fila a la que se le completó el autor aparecía sin autor."""
    aira.works = {"D": {"authors": ["Ana Gómez", "Luis Paz"], "title": "T"}}
    lot.load({"id": "x", "title": "T", "type": "Articulo", "doi": "D"}, {"id": "ok", **COMPLETE})
    await lot.search()
    row = lot.sanitize()["x"]
    assert "author" not in row
    assert {key: value for key, value in row.items() if is_review_column(key)} == {
        "dedup_row_id": "x", "quarantine_reason": "Sin fecha",
        "enriquecido_estado": "confirmed", "enriquecido_author": "Ana Gómez || Luis Paz",
        "sugerencia_estado": "not_searched",
    }


@pytest.mark.asyncio
async def test_quarantine_shows_the_best_candidate_and_two_alternatives(aira, lot):
    aira.resolved = {"Sin fecha": {"status": "AMBIGUOUS", "candidates": [
        candidate(title="Cuarta", title_score=0.5, author_match=False),
        candidate(title="Tercera", title_score=0.8, author_match=False, year=2001, openalex_id="https://openalex.org/W3"),
        candidate(title="Segunda\nobra", title_score=0.9, author_match=False, doi="10.1/2"),
        candidate(
            title="Primera", title_score=0.97, author_match=True, year_diff=None, year=2019, authors=["Ana Gómez", "L. Paz"],
            openalex_id="W1", type="book-chapter", isbn="978-VOLUMEN", journal="Un libro",
        ),
    ]}}
    lot.load({"id": "x", "title": "Sin fecha", "author": "Gómez, A.", "type": "Articulo"}, {"id": "ok", **COMPLETE})
    await lot.search()
    row = lot.sanitize()["x"]
    assert {key: value for key, value in row.items() if key.startswith("sugerencia_")} == {
        "sugerencia_estado": "ambiguous", "sugerencia_title": "Primera", "sugerencia_author": "Ana Gómez || L. Paz",
        "sugerencia_date": "2019", "sugerencia_type": "book-chapter", "sugerencia_citation": "Un libro",
        "sugerencia_url": "https://openalex.org/W1",
        "sugerencia_evidencia": "Título 0,97 · coincide un autor · año: sin dato",
        "sugerencia_alternativas": "Segunda obra https://doi.org/10.1/2 | Tercera (2001) https://openalex.org/W3",
    }
    assert row["enriquecido_estado"] == "no_identifier"


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved, status", [
    ({}, "not_found"), ({"status": "ERROR", "sources_failed": ["openalex"]}, "error"),
])
async def test_quarantine_says_when_nothing_was_found(aira, lot, resolved, status):
    aira.resolved = {"Sin fecha": resolved}
    lot.load({"id": "x", "title": "Sin fecha", "author": "A", "type": "Articulo"}, {"id": "ok", **COMPLETE})
    await lot.search()
    row = lot.sanitize()["x"]
    assert {key: row[key] for key in row if key.startswith("sugerencia_")} == {"sugerencia_estado": status}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"enrichment_enabled": False},              # las rutas son de un lote anterior del mismo thread
    {"enrichment_results_path": None, "enrichment_suggestions_path": None},  # se siguió sin enriquecer
])
async def test_without_enrichment_there_are_no_new_columns(aira, lot, change):
    lot.load({"id": "x", "title": "Sin fecha", "author": "A", "type": "Articulo"}, {"id": "ok", **COMPLETE})
    await lot.search()
    lot.state |= change
    assert [key for key in lot.sanitize()["x"] if is_review_column(key)] == ["dedup_row_id", "quarantine_reason"]


@pytest.mark.asyncio
async def test_results_of_another_csv_are_not_shown(aira, lot):
    """Las filas se identifican por posición: con otro CSV, el dato iría a la fila equivocada."""
    lot.load({"id": "x", "title": "Sin fecha", "author": "A", "type": "Articulo"}, {"id": "ok", **COMPLETE})
    await lot.search()
    lot.load({"id": "ok", **COMPLETE}, {"id": "y", "title": "Otra", "author": "A", "type": "Articulo"})
    assert [key for key in lot.sanitize()["y"] if is_review_column(key)] == ["dedup_row_id", "quarantine_reason"]


@pytest.mark.asyncio
async def test_repeating_the_node_replaces_its_rows(aira, lot):
    """Aunque la segunda vez haya más información, la fila no se duplica."""
    lot.load({"id": "x", "title": "Sin fecha", "author": "A", "type": "Articulo"}, {"id": "ok", **COMPLETE})
    start = dict(lot.state)
    assert "sugerencia_estado" not in lot.sanitize()["x"]
    lot.state = start
    aira.resolved = {"Sin fecha": _matched(title="Encontrada")}
    await lot.search()
    lot.sanitize()
    (row,) = _read(lot.state["pending_to_review_csv_path"]).to_dict("records")
    assert row["sugerencia_title"] == "Encontrada"


# ---------------------------------------------------------------------------
# Reimportación
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reimporting_the_quarantine_drops_the_review_columns(aira, lot, tmp_path):
    aira.resolved = {"Sin fecha": _matched(title="SUGERIDO", doi="10.9/SUGERIDO", year=1987)}
    aira.works = {"D": {"journal": "Revista"}}
    lot.load(
        {"id": "x", "title": "Sin fecha", "author": "A", "type": "Articulo"},
        {"id": "y", "title": "Con DOI", "author": "B", "type": "Articulo", "doi": "D"}, {"id": "ok", **COMPLETE},
    )
    await lot.search()
    lot.sanitize()
    pending = lot.state["pending_to_review_csv_path"]
    before = Path(pending).read_bytes()
    second = tmp_path / "segundo"
    result = validate_input_csvs_node({"source_csv_path": pending, "workspace_dir": str(second)})
    df = _read(result["source_csv_path"])
    assert list(df.columns) == COLUMNS and list(df["id"]) == ["x", "y"]
    assert "SUGERIDO" not in Path(result["source_csv_path"]).read_text(encoding="utf-8")
    assert Path(pending).read_bytes() == before


def test_review_columns_do_not_count_as_a_title(tmp_path):
    path = tmp_path / "pending.csv"
    pd.DataFrame({"id": ["1"], "Sugerencia_title": ["X"], "sugerencia_doi": ["10.1/a"]}).to_csv(path, index=False)
    result = validate_input_csvs_node({"source_csv_path": str(path)})
    assert result["termination"]["cause"].code == "INPUT_CSV_MISSING_COLUMNS"


# ---------------------------------------------------------------------------
# Reanudación
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_retry_only_searches_the_missing_batches(aira, lot):
    """60 búsquedas son tres tandas de 25: falla la tercera y la segunda corrida pide solo esa."""
    titles = [f"Obra {i}" for i in range(60)]
    aira.resolved = {title: _matched(title=f"{title} bis") for title in titles}
    lot.load(*({"id": title, "title": title, "author": "A", "type": "Articulo"} for title in titles), {"id": "ok", **COMPLETE})
    lot.state |= await enrich_metadata_node(lot.state)
    aira.failures = [None, None, httpx.ConnectError("caída")]
    with pytest.raises(ServiceUnavailable):
        await suggest_matches_node(lot.state)
    aira.resolve_calls.clear()
    lot.state |= await suggest_matches_node(lot.state)

    assert aira.searched == titles[50:]
    assert (lot.state["suggestion_stats"]["matched"], lot.state["suggestion_stats"]["searched"]) == (60, 60)
    pending = lot.sanitize()
    assert all(pending[title]["sugerencia_title"] == f"{title} bis" for title in titles)


@pytest.mark.asyncio
async def test_missing_csv_is_reported(aira, tmp_path):
    result = await suggest_matches_node({"generic_source_csv_path": str(tmp_path / "no.csv")})
    assert result["termination"]["cause"].code == "GENERIC_CSV_MISSING"
    assert aira.resolve_calls == []
