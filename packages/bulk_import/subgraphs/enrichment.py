"""
Subgrafo de enriquecimiento de metadatos (spec 019).

Corre sobre el CSV genérico de la fuente, antes de la deduplicación: con más datos se detectan mejor los
duplicados y menos filas van a cuarentena. Es opcional: se activa con `enrichment_enabled`.

Los datos los da AIRA. Las reglas de qué se busca y qué se escribe están en
`packages/bulk_import/nodes/enrichment_nodes.py`.

Topología:
  START
    ├─ (skip)   → END
    └─ (enrich) → EnrichMetadata → SuggestMatches → END

  AIRA falla en un nodo: ErrorReview[<nodo>] ─reintentar→ <nodo> · seguir sin AIRA→ END · abort→ END

Son dos nodos porque los datos no son igual de confiables: `EnrichMetadata` completa el CSV por DOI o ISBN
y `SuggestMatches` busca por título obras parecidas, solo para el revisor de la cuarentena.
"""

from langgraph.graph import END, START, StateGraph

from packages.bulk_import.errors.wiring import add_error_edges, add_error_review, add_node
from packages.bulk_import.nodes.enrichment_nodes import (
    ENRICH_REVIEW_OPTIONS,
    SUGGEST_REVIEW_OPTIONS,
    enrich_metadata_node,
    route_enrichment,
    suggest_matches_node,
)
from packages.bulk_import.state import State


async def build_enrichment_subgraph():
    """
    Construye y compila el subgrafo de enriquecimiento de metadatos.

    Returns:
        Grafo compilado listo para ser añadido como nodo al subgrafo de crosswalk y deduplicación.
    """
    graph = StateGraph(State)

    add_node(graph, "EnrichMetadata", enrich_metadata_node)
    add_error_review(graph, "EnrichMetadata", options=ENRICH_REVIEW_OPTIONS)
    add_node(graph, "SuggestMatches", suggest_matches_node)
    add_error_review(graph, "SuggestMatches", options=SUGGEST_REVIEW_OPTIONS)

    graph.add_conditional_edges(START, route_enrichment, {"enrich": "EnrichMetadata", "skip": END})
    add_error_edges(graph, "EnrichMetadata", "SuggestMatches")
    add_error_edges(graph, "SuggestMatches", END)

    return graph.compile(name="EnrichmentSubgraph")
