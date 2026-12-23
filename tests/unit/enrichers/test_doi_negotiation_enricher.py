"""
Tests unitarios de `DOINegotiationEnricher`: distingue "no encontrado" de "no se pudo consultar" (D21 de H6).
"""

from unittest.mock import AsyncMock

import httpx
import pytest

from packages.bulk_import.clients.enrichers.base_enricher import EnricherServiceError
from packages.bulk_import.clients.enrichers.doi_negotiation_enricher import DOINegotiationEnricher


def _enricher(answer) -> DOINegotiationEnricher:
    enricher = DOINegotiationEnricher()
    enricher._session.get = AsyncMock(side_effect=[answer])
    return enricher


def _response(status: int, **kwargs) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("GET", "https://doi.org/10.1/x"), **kwargs)


@pytest.mark.asyncio
async def test_found():
    result = await _enricher(_response(200, json={"title": "Un título"})).enrich_by_doi("10.1/x", schema="generic")
    assert result["title"] == "Un título"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 404, 406, 415])
async def test_not_found_is_empty(status):
    """404: el DOI no existe. 406/415: su agencia no ofrece CSL JSON. 204: no tiene metadatos."""
    assert await _enricher(_response(status)).enrich_by_doi("10.1/x") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    httpx.ConnectTimeout("lento"), _response(500), _response(503), _response(200, text="<html>no es JSON</html>"),
], ids=["timeout", "500", "503", "no_json"])
async def test_service_failure_raises(answer):
    with pytest.raises(EnricherServiceError, match="DOINegotiation"):
        await _enricher(answer).enrich_by_doi("10.1/x")
