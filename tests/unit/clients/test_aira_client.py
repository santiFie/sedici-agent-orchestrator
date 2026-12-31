"""
Tests del contrato con AIRA (`AiraClient`, spec 019) contra un transporte HTTP simulado.

  - La forma exacta de cada request: AIRA rechaza la tanda entera si un campo sobra.
  - La lectura de las respuestas reales de su guía (`tests/fixtures/aira/`), una por estado.
  - La traducción de cada falla a una excepción de `packages.clients.errors`.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from packages.clients.aira import AiraClient, BaseFields, EnrichItem, ResolveItem
from packages.clients.errors import (
    ProtocolMismatch,
    RequestRejected,
    ServiceFailed,
    ServiceNotConfigured,
    ServiceTimeout,
    ServiceUnavailable,
)

_FIXTURES = Path(__file__).parents[2] / "fixtures" / "aira"


def _load(name: str) -> dict:
    return json.loads((_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _client(handler, base_url: str = "http://aira.test") -> AiraClient:
    client = AiraClient(base_url)
    client._session = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=client._session.timeout)
    return client


def _answering(status: int, **response) -> AiraClient:
    return _client(lambda request: httpx.Response(status, **response))


def _enrich_items(*item_ids: str) -> list[EnrichItem]:
    return [EnrichItem(item_id=item_id, doi=f"10.1/{item_id}") for item_id in item_ids]


def _resolve_items(*item_ids: str) -> list[ResolveItem]:
    return [ResolveItem(item_id=item_id, title="Un título") for item_id in item_ids]


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_enrich_request_has_only_the_fields_aira_accepts():
    """Un campo desconocido, o un identificador en `null` de más, no puede aparecer en el cuerpo."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_load("enrich_response"))

    async with _client(handler, "http://aira.test/") as client:
        await client.enrich([
            EnrichItem(item_id="fila-1", doi="10.1/a", base_fields=BaseFields(title="Título")),
            EnrichItem(item_id="fila-4", isbn="978-1"),
        ])

    (request,) = seen
    assert (request.method, str(request.url)) == ("POST", "http://aira.test/api/v2/pipeline/enrich")
    assert json.loads(request.content) == {"items": [
        {"item_id": "fila-1", "doi": "10.1/a", "base_fields": {"title": "Título"}},
        {"item_id": "fila-4", "isbn": "978-1", "base_fields": {"title": ""}},
    ]}
    assert client._session.is_closed


@pytest.mark.asyncio
async def test_resolve_request_matches_the_example_of_the_guide():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_load("resolve_response"))

    expected = _load("resolve_request")
    async with _client(handler) as client:
        await client.resolve([ResolveItem(**item) for item in expected["items"]])

    assert str(seen[0].url) == "http://aira.test/api/v2/pipeline/resolve"
    assert json.loads(seen[0].content) == expected


def test_timeout_waits_for_slow_batches_but_fails_fast_to_connect():
    timeout = AiraClient("http://aira.test", timeout=120)._session.timeout
    assert (timeout.read, timeout.connect) == (120, 5.0)


# ---------------------------------------------------------------------------
# Respuestas reales
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reads_real_enrich_responses():
    async with _answering(200, json=_load("enrich_response")) as client:
        enriched, not_found = await client.enrich(_enrich_items("fila-1", "fila-4"))
    assert (enriched.enrichment_status, not_found.enrichment_status) == ("ENRICHED", "NOT_FOUND")
    metadata = enriched.metadata
    assert metadata.authors == ("Julio Schvartzman",)
    assert (metadata.year, metadata.publication_date, metadata.document_type) == (2014, "2014-01-01", "article")
    assert (metadata.journal, metadata.issn, metadata.doi) == ("Orbis tertius", "0328-8188", None)

    async with _answering(200, json=_load("enrich_partial_error_response")) as client:
        partial, error = await client.enrich(_enrich_items("fila-5", "fila-1"))
    assert (partial.enrichment_status, partial.sources_matched, partial.sources_failed) == (
        "PARTIAL", ("crossref",), ("openalex",),
    )
    assert (error.enrichment_status, error.sources_matched, error.sources_failed) == ("ERROR", (), ("openalex",))


@pytest.mark.asyncio
async def test_reads_real_resolve_responses():
    async with _answering(200, json=_load("resolve_response")) as client:
        matched, ambiguous, not_found = await client.resolve(_resolve_items("fila-1", "fila-2", "fila-3"))
    assert [r.status for r in (matched, ambiguous, not_found)] == ["MATCHED", "AMBIGUOUS", "NOT_FOUND"]
    assert matched.match == matched.candidates[0]
    assert (matched.match.openalex_id, matched.match.title_score, matched.match.year_diff) == ("W2167506158", 1.0, 0)
    assert (ambiguous.match, ambiguous.candidates[0].year_diff) == (None, 10)
    assert not_found.candidates == ()

    async with _answering(200, json=_load("resolve_error_response")) as client:
        (error,) = await client.resolve(_resolve_items("fila-1"))
    assert (error.status, error.sources_failed) == ("ERROR", ("openalex",))


@pytest.mark.asyncio
async def test_results_follow_the_request_order():
    """Se relacionan por `item_id`: un corrimiento le daría a una obra los datos de otra."""
    body = _load("enrich_response")
    body["items"].reverse()
    async with _answering(200, json=body) as client:
        results = await client.enrich(_enrich_items("fila-1", "fila-4"))
    assert [r.item_id for r in results] == ["fila-1", "fila-4"]


@pytest.mark.asyncio
async def test_new_fields_in_the_response_are_ignored():
    body = _load("enrich_response")
    body["version"] = "3"
    body["items"][0]["nuevo"] = body["items"][0]["metadata"]["nuevo"] = 1
    async with _answering(200, json=body) as client:
        assert len(await client.enrich(_enrich_items("fila-1", "fila-4"))) == 2


# ---------------------------------------------------------------------------
# Fallas
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_missing_url_does_not_send_anything():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("No tiene que salir ningún request")

    for base_url in ("", "  ", None):
        async with _client(handler, base_url) as client:
            with pytest.raises(ServiceNotConfigured, match="AIRA_API_URL") as info:
                await client.enrich(_enrich_items("a"))
        assert info.value.service == "aira"


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected", [
    (422, RequestRejected),
    (500, ServiceFailed),
    (503, ServiceUnavailable),
    (404, ProtocolMismatch),  # versión de AIRA sin el endpoint, o URL de otro servicio
])
async def test_http_errors_are_translated(status, expected):
    body = _load("enrich_422") if status == 422 else {"detail": "Error interno del servidor"}
    for call, items in (("enrich", _enrich_items("a")), ("resolve", _resolve_items("a"))):
        async with _answering(status, json=body) as client:
            with pytest.raises(expected) as info:
                await getattr(client, call)(items)
        assert (type(info.value), info.value.service, info.value.http_status) == (expected, "aira", status)
        # El detalle de un 422 dice qué obra lo causó
        assert json.loads(info.value.detail) == body


@pytest.mark.asyncio
@pytest.mark.parametrize("raised, expected", [
    (httpx.ReadTimeout, ServiceTimeout),
    (httpx.ConnectError, ServiceUnavailable),
])
async def test_network_errors_are_translated(raised, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        raise raised("falla de red", request=request)

    async with _client(handler) as client:
        with pytest.raises(expected) as info:
            await client.enrich(_enrich_items("a"))
    assert type(info.value) is expected and info.value.service == "aira"


def _without_doi_key(body: dict) -> None:
    del body["items"][0]["metadata"]["doi"]


def _with_unknown_status(body: dict) -> None:
    body["items"][0]["enrichment_status"] = "QUEUED"


def _with_missing_item(body: dict) -> None:
    body["items"].pop()


def _with_foreign_item(body: dict) -> None:
    body["items"][1]["item_id"] = "otra-fila"


def _with_repeated_item(body: dict) -> None:
    body["items"].append(body["items"][0])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    _without_doi_key, _with_unknown_status, _with_missing_item, _with_foreign_item, _with_repeated_item,
])
async def test_unexpected_response_is_a_protocol_error(change):
    """Un campo que falta no se toma por un dato vacío, y un resultado sin dueño no se aplica a nadie."""
    body = _load("enrich_response")
    change(body)
    async with _answering(200, json=body) as client:
        with pytest.raises(ProtocolMismatch) as info:
            await client.enrich(_enrich_items("fila-1", "fila-4"))
    assert info.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"<html>otro servicio</html>", b"", b"[]"])
async def test_body_that_is_not_the_expected_json(content):
    async with _answering(200, content=content) as client:
        with pytest.raises(ProtocolMismatch):
            await client.resolve(_resolve_items("a"))


@pytest.mark.asyncio
async def test_repeated_item_ids_are_a_bug_of_the_caller():
    async with _answering(200, json=_load("enrich_response")) as client:
        with pytest.raises(ValueError, match="únicos"):
            await client.enrich(_enrich_items("fila-1", "fila-1"))
