"""
Tests de `AiraEnricher` (spec 019): tandas, orden de los identificadores y qué se entrega en cada estado.

Un cliente simulado conoce algunas obras y registra cada solicitud. La forma de los requests y de las
respuestas se prueba en `test_aira_client.py`.
"""

from __future__ import annotations

from typing import Optional

import pytest

from packages.clients.aira import (
    ENRICH_BATCH_SIZE,
    RESOLVE_BATCH_SIZE,
    AiraEnricher,
    EnrichedItem,
    ResolvedItem,
    WorkCandidate,
    WorkMetadata,
    WorkRecord,
)
from packages.clients.errors import ServiceUnavailable


def _metadata(title: str) -> WorkMetadata:
    return WorkMetadata(**{**dict.fromkeys(WorkMetadata.model_fields), "title": title, "authors": ("Ana Pérez",)})


def _candidate(name: str, score: float = 0.9, author: bool = True, year_diff: Optional[int] = 0) -> WorkCandidate:
    return WorkCandidate(
        doi=None, isbn=None, openalex_id=name, title=name, authors=(), year=None, journal=None, type=None,
        source="openalex", title_score=score, author_match=author, year_diff=year_diff,
    )


class FakeAira:
    """
    Cliente simulado. `works` asocia un identificador con el estado que devuelve AIRA (`NOT_FOUND` si
    no está) y `resolved`, un título con su respuesta. Falla en la solicitud número `fail_at`.
    """

    def __init__(self, works=None, resolved=None, fail_at: Optional[int] = None):
        self.works = works or {}
        self.resolved = resolved or {}
        self.fail_at = fail_at
        self.enrich_calls: list[list] = []
        self.resolve_calls: list[list] = []

    async def enrich(self, items):
        self.enrich_calls.append(list(items))
        if len(self.enrich_calls) == self.fail_at:
            raise ServiceUnavailable("aira", "caída")
        return [
            EnrichedItem(
                item_id=item.item_id, enrichment_status=self.works.get(item.doi or item.isbn, "NOT_FOUND"),
                sources_matched=(), sources_failed=(), metadata=_metadata(f"Obra {item.doi or item.isbn}"),
            )
            for item in items
        ]

    async def resolve(self, items):
        self.resolve_calls.append(list(items))
        empty = {"status": "NOT_FOUND", "match": None, "candidates": ()}
        return [
            ResolvedItem(item_id=item.item_id, sources_failed=(), **self.resolved.get(item.title, empty))
            for item in items
        ]

    def sent(self) -> list[list[tuple[str, Optional[str], Optional[str]]]]:
        return [[(item.item_id, item.doi, item.isbn) for item in call] for call in self.enrich_calls]


async def _collect(batches) -> list:
    return [result async for batch in batches for result in batch]


async def _enrich(aira: FakeAira, *records: WorkRecord) -> list:
    return await _collect(AiraEnricher(aira).enrich(records))


async def _suggest(aira: FakeAira, *records: WorkRecord) -> list:
    return await _collect(AiraEnricher(aira).suggest(records))


# ---------------------------------------------------------------------------
# enrich
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("record, works, sent, status, identifier", [
    (WorkRecord("1", doi=" D "), {"D": "ENRICHED"}, [("D", None)], "confirmed", "doi"),
    (WorkRecord("1", isbn="I"), {"I": "ENRICHED"}, [(None, "I")], "confirmed", "isbn"),
    # Con los dos se usa el DOI: el ISBN puede ser el del libro que contiene al capítulo
    (WorkRecord("1", doi="D", isbn="I"), {"D": "PARTIAL", "I": "ENRICHED"}, [("D", None)], "partial", "doi"),
    (WorkRecord("1", doi="D", isbn="I"), {"I": "ENRICHED"}, [("D", None), (None, "I")], "confirmed", "isbn"),
    (WorkRecord("1", doi="D", isbn="I"), {}, [("D", None), (None, "I")], "not_found", "isbn"),
    # No se sabe si el DOI existe: no se cambia de obra por una falla de un catálogo
    (WorkRecord("1", doi="D", isbn="I"), {"D": "ERROR", "I": "ENRICHED"}, [("D", None)], "error", "doi"),
    (WorkRecord("1", doi="D"), {}, [("D", None)], "not_found", "doi"),
], ids=["doi", "isbn", "los dos", "doi desconocido", "ninguno existe", "doi con error", "sin isbn"])
async def test_identifier_order(record, works, sent, status, identifier):
    aira = FakeAira(works)
    (result,) = await _enrich(aira, record)
    assert [(doi, isbn) for call in aira.sent() for _, doi, isbn in call] == sent
    assert (result.record_id, result.status, result.identifier) == ("1", status, identifier)
    # `metadata` repite lo enviado si la obra no se encontró: no se puede entregar como confirmado
    assert (result.metadata is not None) == (status in ("confirmed", "partial"))


@pytest.mark.asyncio
async def test_records_without_identifier_are_never_sent():
    aira = FakeAira({"D": "ENRICHED"})
    results = await _enrich(aira, WorkRecord("1", title="Sin identificador", doi="  "), WorkRecord("2", doi="D"))
    assert {r.record_id: r.status for r in results} == {"1": "no_identifier", "2": "confirmed"}
    assert aira.sent() == [[("2", "D", None)]]

    aira = FakeAira()
    assert [r.metadata for r in await _enrich(aira, WorkRecord("1"))] == [None]
    assert aira.enrich_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("count, sizes", [
    (0, []), (1, [1]), (ENRICH_BATCH_SIZE, [ENRICH_BATCH_SIZE]), (ENRICH_BATCH_SIZE + 1, [ENRICH_BATCH_SIZE, 1]),
])
async def test_enrich_batches(count, sizes):
    aira = FakeAira({f"D{i}": "ENRICHED" for i in range(count)})
    results = await _enrich(aira, *(WorkRecord(str(i), doi=f"D{i}") for i in range(count)))
    assert [len(call) for call in aira.enrich_calls] == sizes
    assert [(r.record_id, r.metadata.title) for r in results] == [(str(i), f"Obra D{i}") for i in range(count)]


@pytest.mark.asyncio
async def test_isbn_fallback_goes_in_one_request_per_batch():
    """Las obras de una tanda que pasan al ISBN van juntas, y cada una recibe su resultado."""
    aira = FakeAira({"D1": "ENRICHED", "I0": "ENRICHED", "I2": "ENRICHED"})
    results = await _enrich(aira, *(WorkRecord(str(i), doi=f"D{i}", isbn=f"I{i}") for i in range(3)))
    assert aira.sent()[1:] == [[("0", None, "I0"), ("2", None, "I2")]]
    assert [r.metadata.title for r in results] == ["Obra I0", "Obra D1", "Obra I2"]


@pytest.mark.asyncio
async def test_finished_batches_are_delivered_before_a_failure():
    """Quien llama puede guardar cada tanda: si AIRA cae después, no se repite."""
    records = [WorkRecord(str(i), doi=f"D{i}") for i in range(ENRICH_BATCH_SIZE + 1)]
    delivered = []
    with pytest.raises(ServiceUnavailable):
        async for batch in AiraEnricher(FakeAira(fail_at=2)).enrich(records):
            delivered.append(len(batch))
    assert delivered == [ENRICH_BATCH_SIZE]


@pytest.mark.asyncio
async def test_single_work_lookups():
    aira = FakeAira({"D": "ENRICHED", "I": "ENRICHED"})
    enricher = AiraEnricher(aira)
    assert (await enricher.enrich_by_doi("D", title="T")).identifier == "doi"
    assert (await enricher.enrich_by_isbn("I")).identifier == "isbn"
    assert (await enricher.enrich_by_doi(" ")).status == "no_identifier"
    assert [call[0].base_fields.title for call in aira.enrich_calls] == ["T", ""]
    assert aira.resolve_calls == []


# ---------------------------------------------------------------------------
# suggest
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_suggest_sends_what_identifies_the_work():
    aira = FakeAira()
    (result,) = await _suggest(aira, WorkRecord("1", title=" T ", doi="D", authors=("Pérez, A.",), year=2020))
    (item,) = aira.resolve_calls[0]
    assert (item.title, item.authors, item.year) == ("T", ("Pérez, A.",), 2020)
    assert (result.status, result.best, result.candidates) == ("not_found", None, ())
    assert aira.enrich_calls == []


@pytest.mark.asyncio
async def test_candidates_are_sorted_by_author_title_and_year():
    candidates = (
        _candidate("otro autor", score=1.0, author=False),
        _candidate("sin año", score=0.9, year_diff=None),
        _candidate("lejos", score=0.9, year_diff=-3),
        _candidate("cerca", score=0.9, year_diff=1),
        _candidate("mejor título", score=0.95, year_diff=9),
    )
    aira = FakeAira(resolved={"T": {"status": "AMBIGUOUS", "match": None, "candidates": candidates}})
    (result,) = await _suggest(aira, WorkRecord("1", title="T"))
    assert result.status == "ambiguous"
    assert [c.title for c in result.candidates] == ["mejor título", "cerca", "lejos", "sin año", "otro autor"]


@pytest.mark.asyncio
async def test_match_goes_first_and_is_still_a_suggestion():
    match, other = _candidate("elegida", score=0.9), _candidate("otra", score=1.0)
    aira = FakeAira(resolved={"T": {"status": "MATCHED", "match": match, "candidates": (other, match)}})
    (result,) = await _suggest(aira, WorkRecord("1", title="T"))
    assert (result.status, result.best, result.candidates) == ("matched", match, (match, other))
    # Sin `metadata`, no se puede pasar por error a lo que completa el CSV
    assert not hasattr(result, "metadata")


@pytest.mark.asyncio
async def test_error_keeps_its_candidates():
    aira = FakeAira(resolved={"T": {"status": "ERROR", "match": None, "candidates": (_candidate("X"),)}})
    (result,) = await _suggest(aira, WorkRecord("1", title="T"))
    assert (result.status, result.best.title) == ("error", "X")


@pytest.mark.asyncio
@pytest.mark.parametrize("count, sizes", [
    (0, []), (1, [1]), (RESOLVE_BATCH_SIZE, [RESOLVE_BATCH_SIZE]), (RESOLVE_BATCH_SIZE + 1, [RESOLVE_BATCH_SIZE, 1]),
])
async def test_suggest_batches_skip_records_without_title(count, sizes):
    aira = FakeAira()
    records = [WorkRecord("sin título", title=" ")] + [WorkRecord(str(i), title=f"T{i}") for i in range(count)]
    results = await _suggest(aira, *records)
    assert [len(call) for call in aira.resolve_calls] == sizes
    assert [r.status for r in results] == ["not_searched"] + ["not_found"] * count


@pytest.mark.asyncio
async def test_repeated_record_ids_are_rejected():
    records = [WorkRecord("1", title="A", doi="A"), WorkRecord("1", title="B", doi="B")]
    for collect in (_enrich, _suggest):
        with pytest.raises(ValueError, match="únicos"):
            await collect(FakeAira(), *records)
