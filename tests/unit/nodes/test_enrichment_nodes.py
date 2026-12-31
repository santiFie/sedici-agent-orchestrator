"""
Tests de `EnrichMetadata` con AIRA simulada (spec 019, plan, nivel 4).

Lo que el nodo garantiza con cualquier catálogo está en `test_enrichment_regression.py`. Acá: las
diferencias aceptadas respecto de los enriquecedores propios (C1–C10), las estadísticas, el archivo de
resultados y la reanudación.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node, route_enrichment
from packages.clients.errors import ServiceFailed, ServiceNotConfigured, ServiceUnavailable
from tests.fixtures.fake_aira import FakeAira

COLUMNS = ["id", "title", "author", "date", "type", "doi", "isbn", "issn", "citation", "subject"]


@pytest.fixture
def aira():
    fake = FakeAira()
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", fake.client):
        yield fake


@pytest.fixture
def generic_csv(tmp_path):
    def write(*rows: dict[str, str]):
        path = tmp_path / "generic_source.csv"
        pd.DataFrame(rows, columns=COLUMNS).fillna("").to_csv(path, index=False)
        return path

    return write


async def _run(path) -> tuple[dict, list[dict]]:
    result = await enrich_metadata_node({"generic_source_csv_path": str(path), "enrichment_enabled": True})
    return result, pd.read_csv(path, dtype=str, keep_default_na=False).to_dict("records")


def _stats(**counts: int) -> dict[str, int]:
    keys = ("enriched", "partial", "not_found", "isbn_mismatch", "skipped", "errors")
    return {"total": sum(counts.values()), **{key: counts.get(key, 0) for key in keys}}


def _results(path) -> list[dict]:
    lines = [json.loads(line) for line in open(path, encoding="utf-8")]
    return [line for line in lines if "row" in line]


def test_route_enrichment():
    assert route_enrichment({"enrichment_enabled": True}) == "enrich"
    assert route_enrichment({"enrichment_enabled": False}) == "skip"
    assert route_enrichment({}) == "skip"


# ---------------------------------------------------------------------------
# Diferencias aceptadas respecto de los enriquecedores propios
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("row", [
    {"id": "1", "issn": "0028-0836"},                               # C1: identifica a la revista
    {"id": "1", "title": "Array programming", "issn": "0028-0836"},  # C2: el título no alcanza
], ids=["C1 issn", "C2 título"])
async def test_rows_without_identifier_are_not_looked_up(aira, generic_csv, row):
    result, (after,) = await _run(generic_csv(row))
    assert after == {**dict.fromkeys(COLUMNS, ""), **row}
    assert result["enrichment_stats"] == _stats(skipped=1)
    assert aira.enrich_calls == aira.resolve_calls == []


@pytest.mark.asyncio
async def test_c3_isbn_with_title_is_looked_up_by_isbn(aira, generic_csv):
    aira.works = {"9781439840955": {"title": "Bayesian Data Analysis: Third Edition", "authors": ["Andrew Gelman"]}}
    _, (after,) = await _run(generic_csv({"id": "1", "title": "Bayesian Data Analysis", "isbn": "9781439840955"}))
    assert after["author"] == "Andrew Gelman"
    assert aira.resolve_calls == []


@pytest.mark.asyncio
async def test_c4_c5_c8_values_come_as_the_catalog_reports_them(aira, generic_csv):
    aira.works = {"10.1/a": {
        "title": "T", "authors": ["Charles R. Harris"], "document_type": "article", "subjects": ["Computer Science"],
    }}
    _, (after,) = await _run(generic_csv({"id": "1", "title": "T", "doi": "10.1/a"}))
    assert (after["author"], after["type"], after["subject"]) == ("Charles R. Harris", "article", "")


@pytest.mark.asyncio
async def test_c7_missing_doi_stays_empty(aira, generic_csv):
    aira.works = {"9781439840955": {"title": "T", "authors": ["A B"]}}
    _, (after,) = await _run(generic_csv({"id": "1", "title": "T", "isbn": "9781439840955"}))
    assert (after["author"], after["doi"]) == ("A B", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("row, status, consulted", [
    # El tipo dice que es una parte: ni se consulta
    ({"type": "Capítulo de libro", "title": "La subjetividad cartesiana"}, "no_identifier", []),
    # El tipo no lo dice (SEDICI usa «Libro» también para capítulos): lo descarta el título
    ({"type": "Libro", "title": "La subjetividad cartesiana"}, "isbn_mismatch", ["978-1"]),
    # Sin título no hay con qué comparar
    ({"type": "Libro"}, "confirmed", ["978-1"]),
], ids=["por el tipo", "por el título", "sin título"])
async def test_c10_isbn_of_the_volume_is_not_applied_to_a_chapter(aira, generic_csv, row, status, consulted):
    aira.works = {"978-1": {"title": "Introducción a la filosofía", "authors": ["Editor Del Libro"]}}
    result, (after,) = await _run(generic_csv({"id": "1", "isbn": "978-1", **row}))
    (line,) = _results(result["enrichment_results_path"])
    assert (line["status"], aira.queries) == (status, consulted)
    assert after["author"] == ("Editor Del Libro" if status == "confirmed" else "")
    assert bool(line["completed"]) == (status == "confirmed")


@pytest.mark.asyncio
async def test_title_is_not_compared_when_the_doi_matches(aira, generic_csv):
    """El catálogo puede tener el título en otro idioma. El archivo guarda los dos, para medirlo."""
    aira.works = {"10.1/a": {"title": "Fern morphogenesis", "authors": ["A B"]}}
    result, (after,) = await _run(generic_csv({"id": "1", "title": "Morfogénesis de helechos", "doi": "10.1/a"}))
    assert (after["author"], after["title"]) == ("A B", "Morfogénesis de helechos")
    (line,) = _results(result["enrichment_results_path"])
    assert (line["source_title"], line["metadata"]["title"]) == ("Morfogénesis de helechos", "Fern morphogenesis")


# ---------------------------------------------------------------------------
# Estadísticas y archivo de resultados
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stats_are_exclusive_and_sum_the_total(aira, generic_csv):
    aira.works = {
        "D1": {"authors": ["A"]}, "D2": {"status": "PARTIAL", "authors": ["B"]}, "D3": {"status": "ERROR"},
        "I1": {"title": "Otra obra completamente distinta"},
    }
    result, rows = await _run(generic_csv(
        *({"id": key, "title": "Un título", "doi": key} for key in ("D1", "D2", "D3", "D4")),
        {"id": "I1", "title": "Un título", "isbn": "I1"}, {"id": "X", "title": "Un título"},
    ))
    stats = result["enrichment_stats"]
    assert stats == _stats(enriched=1, partial=1, errors=1, not_found=1, isbn_mismatch=1, skipped=1)
    assert stats["total"] == sum(value for key, value in stats.items() if key != "total") == len(rows)
    assert [row["author"] for row in rows] == ["A", "B", "", "", "", ""]


@pytest.mark.asyncio
async def test_results_file_says_what_was_completed(aira, generic_csv):
    aira.works = {"10.1/a": {"title": "Del catálogo", "authors": ["A", "B"], "year": 2020}}
    path = generic_csv({"id": "1", "title": "Propio", "doi": "10.1/a"}, {"id": "2", "title": "T"})
    result, _ = await _run(path)
    assert result["enrichment_results_path"] == str(path.parent / "enrichment_results.jsonl")
    lines = {line["row"]: line for line in _results(result["enrichment_results_path"])}
    assert lines[0]["completed"] == {"author": "A || B", "date": "2020"}
    assert (lines[0]["status"], lines[0]["identifier"], lines[0]["sources_matched"]) == ("confirmed", "doi", ["crossref"])
    assert (lines[1]["status"], lines[1]["completed"], lines[1]["metadata"]) == ("no_identifier", {}, None)


@pytest.mark.asyncio
async def test_untouched_csv_is_not_rewritten(aira, generic_csv):
    path = generic_csv({"id": "1", "title": "T", "doi": "10.1/no"})
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    before = path.read_bytes()
    await _run(path)
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# Fallas y reanudación
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("failure, expected", [
    (httpx.ConnectError("caída"), ServiceUnavailable), (500, ServiceFailed),
])
async def test_failures_escape_and_keep_the_csv(aira, generic_csv, failure, expected):
    path = generic_csv({"id": "1", "title": "T", "doi": "10.1/a"})
    before = path.read_bytes()
    aira.failures = [failure]
    with pytest.raises(expected):
        await _run(path)
    assert path.read_bytes() == before and aira.closed


@pytest.mark.asyncio
async def test_missing_url_is_reported_by_the_client(aira, generic_csv):
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", lambda: aira.client("")):
        with pytest.raises(ServiceNotConfigured):
            await _run(generic_csv({"id": "1", "title": "T", "doi": "10.1/a"}))


def _many(count: int = 120) -> list[dict[str, str]]:
    return [{"id": str(i), "title": f"T{i}", "doi": f"D{i}"} for i in range(count)]


@pytest.mark.asyncio
async def test_retry_only_asks_for_the_missing_batches(aira, generic_csv):
    """Falla la tercera tanda: la segunda corrida pide solo esa y el resultado es el de una sin fallas."""
    aira.works = {f"D{i}": {"authors": [f"Autor {i}"]} for i in range(120)}
    path = generic_csv(*_many())
    aira.failures = [None, None, httpx.ReadTimeout("demora")]
    with pytest.raises(ServiceUnavailable):
        await _run(path)
    assert len(aira.queries) == 120

    aira.enrich_calls.clear()
    result, rows = await _run(path)
    assert aira.queries == [f"D{i}" for i in range(100, 120)]
    assert [row["author"] for row in rows] == [f"Autor {i}" for i in range(120)]
    assert result["enrichment_stats"] == _stats(enriched=120)


@pytest.mark.asyncio
async def test_rerun_after_writing_the_csv_does_not_ask_again(aira, generic_csv):
    """El proceso muere después de escribir el CSV: la corrida siguiente conserva qué se había completado."""
    aira.works = {"10.1/a": {"authors": ["A"]}}
    path = generic_csv({"id": "1", "title": "T", "doi": "10.1/a"})
    first, rows = await _run(path)
    lines = _results(first["enrichment_results_path"])
    assert await _run(path) == (first, rows)
    assert _results(first["enrichment_results_path"]) == lines
    assert aira.queries == ["10.1/a"]


@pytest.mark.asyncio
async def test_rows_with_error_are_asked_again(aira, generic_csv):
    aira.works = {"D1": {"status": "ERROR"}, "D2": {"authors": ["B"]}}
    path = generic_csv({"id": "1", "title": "T", "doi": "D1"}, {"id": "2", "title": "T", "doi": "D2"})
    await _run(path)
    aira.works["D1"] = {"authors": ["A"]}
    result, rows = await _run(path)
    assert aira.queries == ["D1", "D2", "D1"]
    assert [row["author"] for row in rows] == ["A", "B"]
    assert result["enrichment_stats"] == _stats(enriched=2)


@pytest.mark.asyncio
async def test_results_of_another_csv_are_not_reused(aira, generic_csv):
    aira.works = {"D1": {"authors": ["A"]}, "D2": {"authors": ["B"]}}
    await _run(generic_csv({"id": "1", "title": "T", "doi": "D1"}))
    _, (row,) = await _run(generic_csv({"id": "1", "title": "T", "doi": "D2"}))
    assert (row["author"], aira.queries) == ("B", ["D1", "D2"])
