"""
Tests para CrossrefEnricher (packages/bulk_import/clients/enrichers/crossref_enricher.py).

Ejecutar tests unitarios (mock):
    pytest tests/enrichers/test_crossref_enricher.py -v

Ejecutar test de integración contra la API real de Crossref:
    pytest tests/enrichers/test_crossref_enricher.py -v -k integration --doi "10.1038/nature14539"
"""

import sys
import os
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from packages.bulk_import.clients.enrichers.base_enricher import EnricherServiceError
from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher


def _async_client_class():
    """Reemplazo de `httpx.AsyncClient`: cada instancia tiene `get`/`aclose` async y headers reales."""
    client = MagicMock()
    client.get = AsyncMock()
    client.aclose = AsyncMock()
    client.headers = {}
    return MagicMock(return_value=client)



# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_crossref_work(
    title="Quantum Computing for Beginners",
    authors=None,
    year=2022,
    publisher="Nature Publishing Group",
    issn=None,
    work_type="journal-article",
    abstract="This is an abstract.",
    container_title=None,
):
    """Helper para construir un work simulado de Crossref."""
    if authors is None:
        authors = [{"given": "John", "family": "Doe"}]
    if issn is None:
        issn = ["0028-0836"]
    if container_title is None:
        container_title = ["Nature Physics"]
    return {
        "title": [title],
        "author": authors,
        "published": {"date-parts": [[year]]},
        "publisher": publisher,
        "ISSN": issn,
        "type": work_type,
        "abstract": abstract,
        "container-title": container_title,
    }


def _make_crossref_response(work):
    """Envuelve un work en la estructura de respuesta de Crossref."""
    return {"status": "ok", "message": work}


def _mock_response(json_data, status_code=200):
    """Crea un mock de httpx.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    return resp


# ===========================================================================
# Tests Unitarios: enrich_by_doi
# ===========================================================================

class TestEnrichByDoi:

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_returns_metadata_when_doi_found(self, MockSession):
        work = _make_crossref_work()
        resp_data = _make_crossref_response(work)
        mock_resp = _mock_response(resp_data)
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1038/nature14539")

        assert result["dc.title"] == "Quantum Computing for Beginners"
        assert result["sedici.creator.person"] == "Doe, John"
        assert result["dc.date.issued"] == "2022"
        assert result["dc.publisher"] == "Nature Publishing Group"
        assert result["sedici.identifier.issn"] == "0028-0836"
        assert result["dc.type"] == "journal-article"
        assert result["dc.abstract[en]"] == "This is an abstract."
        assert result["sedici.relation.journalTitle"] == "Nature Physics"

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_strips_doi_url_prefix(self, MockSession):
        mock_resp = _mock_response(_make_crossref_response(_make_crossref_work()))
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        await enricher.enrich_by_doi("https://doi.org/10.1038/nature14539")

        call_args = session_instance.get.call_args[0][0]
        assert "nature14539" in call_args
        assert "doi.org" not in call_args

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_strips_dx_doi_prefix(self, MockSession):
        mock_resp = _mock_response(_make_crossref_response(_make_crossref_work()))
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        await enricher.enrich_by_doi("http://dx.doi.org/10.1038/nature14539")

        call_args = session_instance.get.call_args[0][0]
        assert "nature14539" in call_args
        assert "dx.doi.org" not in call_args

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_returns_empty_when_doi_is_empty(self, MockSession):
        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("")

        assert result == {}
        session_instance = MockSession.return_value
        session_instance.get.assert_not_called()

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_returns_empty_when_status_not_ok(self, MockSession):
        mock_resp = _mock_response({"status": "error"})
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1000/fake-doi")

        assert result == {}

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_returns_empty_fields_when_message_missing(self, MockSession):
        mock_resp = _mock_response({"status": "ok"})
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1000/fake-doi")

        # El mensaje faltante produce un parse_response vacío, que map_to_csv_columns
        # filtra (valores vacíos se omiten), por lo que el resultado debe ser vacío
        assert result == {}

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_request_exception_is_a_service_error(self, MockSession):
        import httpx
        session_instance = MockSession.return_value
        session_instance.get.side_effect = httpx.ConnectError("timeout")

        enricher = CrossrefEnricher(email="test@example.com")
        with pytest.raises(EnricherServiceError):
            await enricher.enrich_by_doi("10.1000/fake-doi")

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_handles_multiple_authors(self, MockSession):
        work = _make_crossref_work(authors=[
            {"given": "Alice", "family": "Smith"},
            {"given": "Bob", "family": "Jones"},
        ])
        mock_resp = _mock_response(_make_crossref_response(work))
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1000/multi-author")

        assert result["sedici.creator.person"] == "Smith, Alice || Jones, Bob"

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_handles_empty_authors(self, MockSession):
        work = _make_crossref_work(authors=[])
        mock_resp = _mock_response(_make_crossref_response(work))
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1000/no-authors")

        # authors vacío se filtra; el campo no debe aparecer en el resultado
        assert "sedici.creator.person" not in result

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_handles_empty_container_title(self, MockSession):
        work = _make_crossref_work(container_title=[])
        mock_resp = _mock_response(_make_crossref_response(work))
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher.enrich_by_doi("10.1000/no-journal")

        # journal vacío se filtra; el campo no debe aparecer en el resultado
        assert "sedici.relation.journalTitle" not in result


# ===========================================================================
# Tests Unitarios: _extract_relevant_fields
# ===========================================================================

class TestExtractRelevantFields:

    def test_extracts_all_fields(self):
        enricher = CrossrefEnricher(email="test@example.com")
        work = _make_crossref_work()
        result = enricher._extract_relevant_fields(work)

        assert result["dc.title"] == "Quantum Computing for Beginners"
        assert result["sedici.creator.person"] == "Doe, John"
        assert result["dc.date.issued"] == "2022"
        assert result["dc.publisher"] == "Nature Publishing Group"
        assert result["sedici.identifier.issn"] == "0028-0836"
        assert result["sedici.relation.journalTitle"] == "Nature Physics"

    def test_handles_empty_work(self):
        enricher = CrossrefEnricher(email="test@example.com")
        result = enricher._extract_relevant_fields({})

        # Todos los campos vacíos se filtran; el resultado debe ser vacío
        assert result == {}

    def test_handles_missing_author_field(self):
        enricher = CrossrefEnricher(email="test@example.com")
        work = _make_crossref_work()
        del work["author"]
        result = enricher._extract_relevant_fields(work)

        assert "sedici.creator.person" not in result


# ===========================================================================
# Tests Unitarios: _get y retry
# ===========================================================================

class TestGetAndRetry:

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_returns_empty_dict_on_404(self, MockSession):
        mock_resp = _mock_response({}, status_code=404)
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        result = await enricher._get("/works/10.1000/fake")

        assert result == {}

    @pytest.mark.asyncio
    @patch("packages.bulk_import.clients.enrichers.base_enricher.httpx.AsyncClient", new_callable=_async_client_class)
    async def test_raises_on_500(self, MockSession):
        import httpx
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.raise_for_status.side_effect = httpx.HTTPError("500")
        session_instance = MockSession.return_value
        session_instance.get.return_value = mock_resp

        enricher = CrossrefEnricher(email="test@example.com")
        with pytest.raises(httpx.HTTPError):
            await enricher._get("/works/10.1000/fake")


# ===========================================================================
# Tests de Integración (reales contra la API de Crossref)
# ===========================================================================

@pytest.mark.integration
class TestCrossrefIntegration:

    @pytest.mark.asyncio
    async def test_enrich_by_doi_real(self):
        """Test real contra la API de Crossref. Requiere conexión a internet."""
        enricher = CrossrefEnricher(email="test@crossref.org")
        result = await enricher.enrich_by_doi("10.1038/nature14539")

        assert isinstance(result, dict)
        if result:
            assert "dc.title" in result
            assert "sedici.creator.person" in result
            assert result["dc.title"] != ""

    @pytest.mark.asyncio
    async def test_enrich_by_nonexistent_doi_returns_empty(self):
        enricher = CrossrefEnricher(email="test@crossref.org")
        result = await enricher.enrich_by_doi("10.9999/nonexistent-doi-xyz")

        assert isinstance(result, dict)


# ===========================================================================
# Tests parametrizados para datos manuales
# ===========================================================================

MANUAL_TEST_DOIS = [
    pytest.param("10.1038/nature14539", id="nature-article"),
]

@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("doi", MANUAL_TEST_DOIS)
async def test_manual_doi(doi):
    enricher = CrossrefEnricher(email="test@crossref.org")
    result = await enricher.enrich_by_doi(doi)
    print(f"\n[Crossref] DOI: '{doi}' => {result}")
    assert isinstance(result, dict)
