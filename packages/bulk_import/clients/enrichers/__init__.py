"""
Enriquecedores de metadatos académicos.

Paquete que expone todos los providers de enriquecimiento y el factory
para crearlos de forma centralizada.
"""

from packages.bulk_import.clients.enrichers.base_enricher import BaseEnricher, BaseEnricherError
from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher, CrossrefEnricherError
from packages.bulk_import.clients.enrichers.openalex_enricher import OpenAlexEnricher, OpenAlexEnricherError
from packages.bulk_import.clients.enrichers.doi_negotiation_enricher import DOINegotiationEnricher, DOINegotiationEnricherError
from packages.bulk_import.clients.enrichers.openlibrary_enricher import OpenLibraryEnricher, OpenLibraryEnricherError
from packages.bulk_import.clients.enrichers.provider_factory import EnricherFactory

__all__ = [
    "BaseEnricher",
    "BaseEnricherError",
    "CrossrefEnricher",
    "CrossrefEnricherError",
    "OpenAlexEnricher",
    "OpenAlexEnricherError",
    "DOINegotiationEnricher",
    "DOINegotiationEnricherError",
    "OpenLibraryEnricher",
    "OpenLibraryEnricherError",
    "EnricherFactory",
]
