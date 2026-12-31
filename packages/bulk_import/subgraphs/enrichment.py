"""
Subgrafo de enriquecimiento de metadatos (spec 019).

Corre sobre el CSV genérico de la fuente, antes de la deduplicación: con más datos se detectan mejor los
duplicados y menos filas van a cuarentena. Es opcional: se activa con `enrichment_enabled`.

Los datos los da AIRA. Las reglas de qué se busca y qué se escribe están en
`packages/bulk_import/nodes/enrichment_nodes.py`.

Topología:
  START
    ├─ (skip)   → END
    └─ (enrich) → EnrichMetadata → END

  AIRA falla: EnrichMetadata → ErrorReview[EnrichMetadata]
                                 ─reintentar→ EnrichMetadata · seguir sin enriquecer→ END · abort→ END
"""

from langgraph.graph import END, START, StateGraph

from packages.bulk_import.errors.wiring import add_error_edges, add_error_review, add_node
from packages.bulk_import.nodes.enrichment_nodes import ENRICH_REVIEW_OPTIONS, enrich_metadata_node, route_enrichment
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

    graph.add_conditional_edges(START, route_enrichment, {"enrich": "EnrichMetadata", "skip": END})
    add_error_edges(graph, "EnrichMetadata", END)

    return graph.compile(name="EnrichmentSubgraph")
