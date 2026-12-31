"""
Contrato con una AIRA real (spec 019). Se saltea si no responde en `AIRA_API_URL` (por defecto, el puerto
8020 de `make up`).

  - Los modelos del cliente contra el esquema que publica el servicio (`/openapi.json`): detecta un campo
    renombrado, quitado u opcional que pasó a ser obligatorio.
  - `/enrich`, `/resolve` y `EnrichMetadata` de punta a punta. Consultan los catálogos externos:
    `/resolve` gasta una búsqueda del cupo diario de OpenAlex.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node
from packages.clients import aira
from packages.clients.aira import AiraClient, AiraEnricher, WorkRecord

URL = os.getenv("AIRA_API_URL") or "http://localhost:8020"
NUMPY = "10.1038/s41586-020-2649-2"


def _available() -> bool:
    try:
        return httpx.get(f"{URL}/api/v1/health", timeout=3).is_success
    except httpx.HTTPError:
        return False


pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _available(), reason=f"AIRA no responde en {URL}")]


@pytest.fixture(scope="module")
def schemas() -> dict:
    return httpx.get(f"{URL}/openapi.json", timeout=10).json()["components"]["schemas"]


@pytest.mark.parametrize("model, schema", [
    (aira.EnrichItem, "EnrichableItem"), (aira.BaseFields, "ExtractedBibliographicFields"),
    (aira.ResolveItem, "ResolvableItem"),
])
def test_requests_have_known_fields_and_every_required_one(schemas, model, schema):
    assert set(model.model_fields) <= set(schemas[schema]["properties"])
    assert set(schemas[schema].get("required", [])) <= set(model.model_fields)


@pytest.mark.parametrize("model, schema", [
    (aira.WorkMetadata, "CanonicalMetadata"), (aira.EnrichedItem, "EnrichedItem"),
    (aira.WorkCandidate, "WorkCandidate"), (aira.ResolvedItem, "ResolvedItem"),
])
def test_responses_have_every_field_the_client_reads(schemas, model, schema):
    assert set(model.model_fields) <= set(schemas[schema]["properties"])


@pytest.mark.asyncio
async def test_real_lookup_by_doi_and_by_title():
    async with AiraClient(URL, timeout=100) as client:
        enricher = AiraEnricher(client)
        found = await enricher.enrich_by_doi(NUMPY)
        record = WorkRecord("1", title="Array programming with NumPy", authors=("Charles R. Harris",), year=2020)
        ((suggestion,),) = [batch async for batch in enricher.suggest([record])]
    assert found.status in ("confirmed", "partial")
    assert found.metadata.title == "Array programming with NumPy"
    assert suggestion.status in ("matched", "ambiguous", "error")


@pytest.mark.asyncio
async def test_enrich_metadata_node_against_aira(tmp_path):
    path = tmp_path / "generic.csv"
    pd.DataFrame([
        {"id": "a", "title": "", "author": "", "date": "", "doi": NUMPY},
        {"id": "b", "title": "Obra inexistente", "author": "", "date": "", "doi": "10.1234/no-existe-xyz"},
        {"id": "c", "title": "Sin identificador", "author": "", "date": "", "doi": ""},
    ]).to_csv(path, index=False)
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", lambda: AiraClient(URL, timeout=100)):
        result = await enrich_metadata_node({"generic_source_csv_path": str(path)})
    stats, df = result["enrichment_stats"], pd.read_csv(path, dtype=str).fillna("")
    assert (stats["total"], stats["enriched"] + stats["partial"], stats["skipped"]) == (3, 1, 1)
    assert list(df["id"]) == ["a", "b", "c"]
    assert df.loc[0, "title"] == "Array programming with NumPy" and df.loc[0, "date"] == "2020"
    assert list(df["author"])[1:] == ["", ""]
