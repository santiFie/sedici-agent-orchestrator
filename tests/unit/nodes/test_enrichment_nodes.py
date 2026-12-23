"""
Tests unitarios para los nodos de Enriquecimiento (packages/bulk_import/nodes/enrichment_nodes.py).
"""

import asyncio
import os
import pandas as pd
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from packages.bulk_import.nodes.enrichment_nodes import (
    EnrichmentChain,
    EnrichmentStrategy,
    enrich_metadata_node,
    route_enrichment,
)
from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricherError
from packages.bulk_import.clients.enrichers.base_enricher import BaseEnricher, EnricherServiceError


class TestRouteEnrichment:
    """Verifica el enrutador condicional del subgrafo de enriquecimiento."""

    def test_route_enrichment_enabled(self):
        assert route_enrichment({"enrichment_enabled": True}) == "enrich"

    def test_route_enrichment_disabled(self):
        assert route_enrichment({"enrichment_enabled": False}) == "skip"
        assert route_enrichment({}) == "skip"


class TestEnrichMetadataNode:
    """Verifica la ejecución de enrich_metadata_node con mocks de APIs externas."""

    @pytest.mark.asyncio
    async def test_enrich_by_doi_crossref(self, tmp_path):
        generic_csv = tmp_path / "generic_source.csv"
        df_init = pd.DataFrame([
            {
                "id": "item_1",
                "title": "Existing Title",
                "author": "",
                "date": "",
                "doi": "10.1000/123",
                "issn": "",
                "isbn": "",
                "citation": "",
            }
        ])
        df_init.to_csv(generic_csv, index=False)

        state = {
            "generic_source_csv_path": str(generic_csv),
            "enrichment_enabled": True,
        }

        mock_crossref = MagicMock(spec=BaseEnricher)
        mock_crossref.enrich_by_doi.return_value = {
            "title": "Crossref Title",
            "author": "Perez, Juan",
            "date": "2024",
            "citation": "Revista Cientifica",
            "doi": "10.1000/123",
        }

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create") as mock_factory, \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health:

            mock_health.return_value = {
                "crossref": True,
                "openalex": True,
                "doi_negotiation": True,
                "openlibrary": True,
            }
            mock_factory.side_effect = lambda name: mock_crossref if name == "crossref" else MagicMock(spec=BaseEnricher)

            res = await enrich_metadata_node(state)

            assert res["enrichment_stats"]["enriched_crossref"] == 1
            df_out = pd.read_csv(generic_csv)
            assert df_out.iloc[0]["title"] == "Existing Title"  # Preservado
            assert df_out.iloc[0]["author"] == "Perez, Juan"    # Enriquecido
            assert str(df_out.iloc[0]["date"]) == "2024"        # Enriquecido

    @pytest.mark.asyncio
    async def test_enrichment_fallback_to_openalex_by_issn(self, tmp_path):
        generic_csv = tmp_path / "generic_source.csv"
        df_init = pd.DataFrame([
            {
                "id": "item_2",
                "title": "",
                "author": "",
                "date": "",
                "doi": "",
                "issn": "0028-0836",
                "isbn": "",
                "citation": "",
            }
        ])
        df_init.to_csv(generic_csv, index=False)

        state = {"generic_source_csv_path": str(generic_csv)}

        mock_openalex = MagicMock(spec=BaseEnricher)
        mock_openalex.enrich_by_issn.return_value = {
            "title": "Nature Article",
            "author": "Smith, J.",
            "issn": "0028-0836",
        }

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create") as mock_factory, \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health:

            mock_health.return_value = {"crossref": True, "openalex": True, "doi_negotiation": True, "openlibrary": True}
            mock_factory.side_effect = lambda name: mock_openalex if name == "openalex" else MagicMock(spec=BaseEnricher)

            res = await enrich_metadata_node(state)

            assert res["enrichment_stats"]["enriched_openalex"] == 1
            df_out = pd.read_csv(generic_csv)
            assert df_out.iloc[0]["title"] == "Nature Article"

    @pytest.mark.asyncio
    async def test_enrichment_handles_provider_errors_gracefully(self, tmp_path):
        generic_csv = tmp_path / "generic_source.csv"
        df_init = pd.DataFrame([
            {
                "id": "item_err",
                "title": "Title",
                "author": "",
                "doi": "10.1000/broken_doi",
                "issn": "",
                "isbn": "",
                "citation": "",
                "date": "",
            }
        ])
        df_init.to_csv(generic_csv, index=False)

        state = {"generic_source_csv_path": str(generic_csv)}

        mock_crossref = MagicMock(spec=BaseEnricher)
        mock_crossref.enrich_by_doi.side_effect = CrossrefEnricherError("429 Rate Limit Exceeded")

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create") as mock_factory, \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health:

            mock_health.return_value = {"crossref": True, "openalex": True, "doi_negotiation": True, "openlibrary": True}
            # Los demás proveedores no encuentran el ítem: la fila queda sin enriquecer por el error de Crossref
            not_found = MagicMock(spec=BaseEnricher)
            for method in ("enrich_by_doi", "enrich_by_title", "enrich_by_issn", "enrich_by_isbn"):
                getattr(not_found, method).return_value = {}
            mock_factory.side_effect = lambda name: mock_crossref if name == "crossref" else not_found

            res = await enrich_metadata_node(state)

            assert res["enrichment_stats"]["errors"] == 1
            assert res["enrichment_stats"]["total"] == 1
            # El archivo no se corrompe
            assert os.path.isfile(generic_csv)

    @pytest.mark.asyncio
    async def test_missing_generic_file_reports_fatal_error(self, tmp_path):
        """Antes de H4 quedaba en `enrichment_stats["error"]` y nadie lo leía."""
        state = {"generic_source_csv_path": str(tmp_path / "no_existe.csv")}
        res = await enrich_metadata_node(state)
        assert res["termination"]["code"] == "GENERIC_CSV_MISSING"
        assert res["termination"]["phase"] == "CrosswalkDedup"


class TestEnrichmentChainFallback:
    """Un proveedor caído no corta la cadena (D21 de H6)."""

    @staticmethod
    def _chain(crossref: AsyncMock, openalex: AsyncMock) -> EnrichmentChain:
        strategies = [
            EnrichmentStrategy("crossref", ["doi"], "enrich_by_doi", "enriched_crossref"),
            EnrichmentStrategy("openalex", ["title"], "enrich_by_title", "enriched_openalex"),
        ]
        providers = {"crossref": MagicMock(enrich_by_doi=crossref), "openalex": MagicMock(enrich_by_title=openalex)}
        return EnrichmentChain(strategies, providers, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("found", "expected"), [
        ({"title": "T"}, ({"title": "T"}, "enriched_openalex")),  # el siguiente proveedor la resuelve: no es un error
        ({}, ({}, "errors")),                                     # nadie la resolvió y uno falló
    ])
    async def test_next_strategy_runs_after_a_service_error(self, found, expected):
        chain = self._chain(AsyncMock(side_effect=EnricherServiceError("Crossref", "503")), AsyncMock(return_value=found))
        assert await chain.enrich(pd.Series({"doi": "10.1/x", "title": "T"})) == expected

    @pytest.mark.asyncio
    async def test_not_found_is_skipped_not_an_error(self):
        chain = self._chain(AsyncMock(return_value={}), AsyncMock(return_value={}))
        assert await chain.enrich(pd.Series({"doi": "10.1/x", "title": "T"})) == ({}, "skipped")


class TestEnrichMetadataConcurrency:
    """Verifica la concurrencia acotada del nodo (semáforo global)."""

    @staticmethod
    def _write_rows(path, count: int) -> None:
        pd.DataFrame([
            {"id": f"item_{i}", "title": "", "author": "", "date": "", "doi": f"10.1000/{i}", "issn": "", "isbn": "", "citation": ""}
            for i in range(count)
        ]).to_csv(path, index=False)

    @pytest.mark.asyncio
    async def test_concurrency_is_bounded_and_results_match_rows(self, tmp_path):
        """Nunca hay más de `ENRICHMENT_MAX_CONCURRENCY` filas en vuelo, y cada fila recibe sus propios datos."""
        import asyncio

        generic_csv = tmp_path / "generic_source.csv"
        self._write_rows(generic_csv, 8)
        in_flight = 0
        peak = 0

        async def by_doi(doi, schema="generic"):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            # Las filas pares tardan más: terminan en otro orden que el del CSV
            await asyncio.sleep(0.02 if doi.endswith(("0", "2", "4", "6")) else 0.0)
            in_flight -= 1
            return {"title": f"Titulo {doi}"}

        mock_crossref = MagicMock(spec=BaseEnricher)
        mock_crossref.enrich_by_doi.side_effect = by_doi

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create") as mock_factory, \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health, \
             patch("packages.bulk_import.nodes.enrichment_nodes.config.ENRICHMENT_MAX_CONCURRENCY", 3):
            mock_health.return_value = {"crossref": True, "openalex": True, "doi_negotiation": True, "openlibrary": True}
            mock_factory.side_effect = lambda name: mock_crossref if name == "crossref" else MagicMock(spec=BaseEnricher)

            res = await enrich_metadata_node({"generic_source_csv_path": str(generic_csv)})

        assert peak == 3
        assert res["enrichment_stats"]["enriched_crossref"] == 8
        df_out = pd.read_csv(generic_csv)
        assert list(df_out["title"]) == [f"Titulo 10.1000/{i}" for i in range(8)]

    @pytest.mark.asyncio
    async def test_unexpected_error_in_one_row_stops_the_node(self, tmp_path):
        """
        Un bug (excepción no prevista) ya no se esconde en `errors`: escapa (nivel 3), las demás
        filas se cancelan, los clientes se cierran y el CSV no se toca.
        """
        generic_csv = tmp_path / "generic_source.csv"
        self._write_rows(generic_csv, 3)
        original = generic_csv.read_bytes()
        finished: list[str] = []

        async def by_doi(doi, schema="generic"):
            if doi == "10.1000/1":
                raise KeyError("respuesta inesperada")
            await asyncio.sleep(0.2)
            finished.append(doi)
            return {"title": "Ok"}

        mock_crossref = MagicMock(spec=BaseEnricher)
        mock_crossref.enrich_by_doi.side_effect = by_doi

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create") as mock_factory, \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health:
            mock_health.return_value = {"crossref": True, "openalex": True, "doi_negotiation": True, "openlibrary": True}
            mock_factory.side_effect = lambda name: mock_crossref if name == "crossref" else MagicMock(spec=BaseEnricher)

            with pytest.raises(KeyError):
                await enrich_metadata_node({"generic_source_csv_path": str(generic_csv)})

        await asyncio.sleep(0.3)
        assert finished == []
        assert mock_crossref.aclose.await_count == 1
        assert generic_csv.read_bytes() == original

    @pytest.mark.asyncio
    async def test_provider_clients_are_closed(self, tmp_path):
        """Los clientes HTTP de los proveedores se cierran al terminar el nodo."""
        generic_csv = tmp_path / "generic_source.csv"
        self._write_rows(generic_csv, 1)
        providers = {}

        def create(name):
            providers[name] = MagicMock(spec=BaseEnricher)
            providers[name].enrich_by_doi.return_value = {}
            return providers[name]

        with patch("packages.bulk_import.nodes.enrichment_nodes.EnricherFactory.create", side_effect=create), \
             patch("packages.bulk_import.nodes.enrichment_nodes._check_provider_health") as mock_health:
            mock_health.return_value = {"crossref": True, "openalex": True, "doi_negotiation": True, "openlibrary": True}
            await enrich_metadata_node({"generic_source_csv_path": str(generic_csv)})

        assert providers and all(p.aclose.await_count == 1 for p in providers.values())
