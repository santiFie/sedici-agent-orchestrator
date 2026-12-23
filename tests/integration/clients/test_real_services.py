"""
Tests de integración de los clientes async contra los servicios reales (H5, migración async).

Requieren `make up` (backend de Crosswalk/Deduplicador, MinIO, extractor de metadatos) y,
para los enrichers, acceso a internet. Cada test se saltea si su servicio no responde.

Qué verifican que los unitarios no pueden:
  - el multipart real de httpx (los archivos se leen en un hilo y se envían como bytes);
  - el login JWT, el polling y la descarga contra el backend de verdad;
  - el timeout de negocio (`timed_out`) con un job real y su clasificación;
  - el cliente de MinIO con timeouts y el endpoint tomado de `config`;
  - PDFIngest contra el extractor real, con concurrencia y orden estable;
  - los enrichers async contra Crossref.
"""

from __future__ import annotations

import os
import socket
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pandas as pd
import pytest
import pytest_asyncio

from packages.bulk_import.clients.crosswalk_client import CrosswalkClient
from packages.bulk_import.clients.deduplicator_client import DeduplicatorApiError, DeduplicatorClient
from packages.bulk_import.errors.classifiers import classify_deduplicate
from packages.bulk_import.nodes.ingest_nodes import _build_minio_client, pdf_ingest_node
from packages.bulk_import.utils.config import config

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA = PROJECT_ROOT / "tests" / "data"
CURATION_PDFS = DATA / "ingest" / "curation"
SPRINGER_CSV = DATA / "crosswalk_dedup" / "source_inputs" / "springer_sample.csv"
SPRINGER_CONFIG = DATA / "crosswalk_dedup" / "configs" / "crosswalk_config_springer.json"
SEDICI_SAMPLE = DATA / "crosswalk_dedup" / "repository" / "sedici_sample.csv"
SEDICI_TO_GENERIC_CONFIG = PROJECT_ROOT / "packages" / "bulk_import" / "scripts" / "crosswalk" / "configs" / "export_10915_crosswalkconfig.json"
PDF_INGEST_OUTPUT = DATA / "crosswalk_dedup" / "generic_inputs" / "pdf_ingest_output.csv"


def _reachable(url_or_hostport: str) -> bool:
    """True si hay algo escuchando en el host:puerto de la URL."""
    parsed = urlparse(url_or_hostport if "//" in url_or_hostport else f"//{url_or_hostport}")
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 80), timeout=2):
            return True
    except OSError:
        return False


requires_backend = pytest.mark.skipif(
    not _reachable(config.CROSSWALK_API_URL), reason="El backend de Crosswalk/Deduplicador no está levantado"
)
requires_minio = pytest.mark.skipif(not _reachable(config.MINIO_ENDPOINT), reason="MinIO no está levantado")
requires_extractor = pytest.mark.skipif(
    not _reachable(config.METADATA_EXTRACTOR_API_URL or "localhost:9600"),
    reason="El extractor de metadatos no está levantado",
)

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Crosswalk y Deduplicador
# ---------------------------------------------------------------------------

@requires_backend
@pytest.mark.asyncio
async def test_crosswalk_client_real_roundtrip():
    """Login JWT, multipart con dos archivos, polling y descarga contra el backend real."""
    async with CrosswalkClient(poll_interval=0.5, poll_timeout=60) as client:
        result = await client.run_crosswalk(str(SPRINGER_CSV), str(SPRINGER_CONFIG))

    header = result.decode("utf-8").splitlines()[0].split(",")
    assert {"doi", "title", "author"} <= set(header)


@requires_backend
@pytest.mark.asyncio
async def test_crosswalk_rejects_an_invalid_config_with_its_http_status():
    """Un config inválido es un rechazo de datos del backend (400), no una falla de red."""
    wrong_config = SEDICI_TO_GENERIC_CONFIG  # sus columnas `left` no existen en el CSV de Springer
    async with CrosswalkClient(poll_interval=0.5, poll_timeout=30) as client:
        with pytest.raises(Exception) as info:
            await client.run_crosswalk(str(SPRINGER_CSV), str(wrong_config))

    assert getattr(info.value, "http_status", None) == 400


@pytest_asyncio.fixture
async def sedici_generic_csv(tmp_path):
    """CSV de SEDICI en formato genérico, generado con el crosswalk real."""
    async with CrosswalkClient(poll_interval=0.5, poll_timeout=60) as client:
        content = await client.run_crosswalk(str(SEDICI_SAMPLE), str(SEDICI_TO_GENERIC_CONFIG))
    path = tmp_path / "generic_sedici.csv"
    path.write_bytes(content)
    return path


@requires_backend
@pytest.mark.asyncio
async def test_deduplicator_client_real_roundtrip(sedici_generic_csv):
    async with DeduplicatorClient(poll_interval=0.5, poll_timeout=120) as client:
        result = await client.detect_duplicates(str(sedici_generic_csv), str(PDF_INGEST_OUTPUT), "h5-integration")

    assert result.decode("utf-8").startswith("id_document1,id_document2")


@requires_backend
@pytest.mark.asyncio
async def test_real_polling_timeout_is_marked_and_classified_as_job_timeout(sedici_generic_csv):
    """
    H5: el job se envía de verdad y se vence el tiempo de espera. La excepción lleva el `job_id`
    real y `timed_out`, y el clasificador la manda a `DEDUP_JOB_TIMEOUT`, no al agente de datos.
    """
    async with DeduplicatorClient(poll_interval=0.1, poll_timeout=0) as client:
        with pytest.raises(DeduplicatorApiError) as info:
            await client.detect_duplicates(str(sedici_generic_csv), str(PDF_INGEST_OUTPUT), "h5-integration")

    assert info.value.timed_out is True
    assert isinstance(info.value.job_id, int)
    classification = classify_deduplicate(info.value, {})
    assert classification.code == "DEDUP_JOB_TIMEOUT"
    assert classification.context["job_id"] == info.value.job_id


# ---------------------------------------------------------------------------
# MinIO y PDFIngest
# ---------------------------------------------------------------------------

@requires_minio
def test_minio_client_uses_configured_endpoint_with_bounded_timeouts():
    client = _build_minio_client()

    assert client._base_url.host == config.MINIO_ENDPOINT
    assert client._http.connection_pool_kw["timeout"].connect_timeout == config.MINIO_CONNECT_TIMEOUT
    assert client._http.connection_pool_kw["timeout"].read_timeout == config.MINIO_READ_TIMEOUT
    assert client.bucket_exists(f"no-existe-{uuid.uuid4().hex}") is False


@pytest.fixture
def temp_bucket():
    """Bucket temporal con tres PDFs de prueba; se borra al terminar."""
    client = _build_minio_client()
    bucket = f"h5-it-{uuid.uuid4().hex[:8]}"
    client.make_bucket(bucket)
    names = ["39-jaiio-ast-03.pdf-PDFA.pdf", "39-jaiio-ast-06.pdf-PDFA.pdf", "sample_ocr_corrupto.pdf"]
    for name in names:
        client.fput_object(bucket, name, str(CURATION_PDFS / name))
    yield bucket, names
    for obj in client.list_objects(bucket):
        client.remove_object(bucket, obj.object_name)
    client.remove_bucket(bucket)


@requires_minio
@requires_extractor
@pytest.mark.asyncio
async def test_pdf_ingest_real_extractor_keeps_bucket_order(temp_bucket, tmp_path):
    """
    PDFIngest con MinIO y el extractor reales, con concurrencia 3: los tres PDFs se procesan
    y el CSV conserva el orden del bucket.

    El extractor real procesa de a un PDF (modelo local), así que la concurrencia no acelera
    la corrida: lo que se verifica es que no rompe el resultado.
    """
    bucket, names = temp_bucket

    with patch("packages.bulk_import.nodes.ingest_nodes.config.PDF_INGEST_MAX_CONCURRENCY", 3):
        result = await pdf_ingest_node({"workspace_dir": str(tmp_path), "minio_bucket": bucket, "minio_prefix": ""})

    assert "node_errors" not in result and "termination" not in result
    df = pd.read_csv(result["source_csv_path"])
    assert list(df["id"]) == sorted(names)
    assert result["pdf_quarantine_path"] is None


@requires_minio
@pytest.mark.asyncio
async def test_pdf_ingest_missing_bucket_is_fatal(tmp_path):
    result = await pdf_ingest_node({
        "workspace_dir": str(tmp_path), "minio_bucket": f"no-existe-{uuid.uuid4().hex}", "minio_prefix": "",
    })

    assert result["termination"]["code"] == "MINIO_BUCKET_NOT_FOUND"


# ---------------------------------------------------------------------------
# Enrichers
# ---------------------------------------------------------------------------

def _internet() -> bool:
    return _reachable("api.crossref.org:443")


@pytest.mark.skipif(not _internet(), reason="Sin acceso a internet")
@pytest.mark.asyncio
async def test_crossref_enricher_real_lookup():
    from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher

    enricher = CrossrefEnricher()
    try:
        result = await enricher.enrich_by_doi("10.1038/nature14539", schema="generic")
    finally:
        await enricher.aclose()

    assert result.get("title")


@pytest.mark.skipif(not _internet(), reason="Sin acceso a internet")
@pytest.mark.asyncio
async def test_enrich_metadata_node_real_providers_concurrently(tmp_path):
    """EnrichMetadata contra Crossref real: las filas con DOI se enriquecen en paralelo y el CSV queda completo."""
    from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node

    dois = ["10.1038/nature14539", "10.1126/science.169.3946.635", "10.1007/978-3-642-33715-4_54"]
    csv_path = tmp_path / "generic.csv"
    pd.DataFrame([
        {"id": f"item_{i}", "title": "", "author": "", "date": "", "doi": doi, "issn": "", "isbn": "", "citation": ""}
        for i, doi in enumerate(dois)
    ]).to_csv(csv_path, index=False)

    with patch("packages.bulk_import.nodes.enrichment_nodes.config.ENRICHMENT_MAX_CONCURRENCY", 3):
        result = await enrich_metadata_node({"generic_source_csv_path": str(csv_path)})

    stats = result["enrichment_stats"]
    assert stats["total"] == 3
    assert stats["errors"] == 0
    assert stats["enriched_crossref"] + stats["enriched_doi_negotiation"] >= 2
    df = pd.read_csv(csv_path, dtype=str).fillna("")
    assert list(df["id"]) == ["item_0", "item_1", "item_2"]  # el orden de las filas no cambia
    assert (df["title"] != "").sum() >= 2
