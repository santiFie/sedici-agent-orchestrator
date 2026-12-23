"""
Subgrafo de Crosswalk y Deduplicación.

Encapsula los pasos 1 a 4 del pipeline:
  Paso 1  — GenerateSourceCrosswalkConfig (agente LLM, si no viene de PDFs)
  Paso 1a — SeparatorRegexReview          (HITL: regex nuevo, o separador que no se pudo resolver)
  Paso 1b — FinalizeSourceCrosswalkConfig (guarda y valida el config tras el HITL)
  Paso 2a — MapSourceToGeneric            (crosswalk fuente → genérico)
  Paso 2b — MapSediciToGeneric            (crosswalk SEDICI → genérico, paralelo)
  Paso 2c — EnrichmentSubgraph            (enriquecimiento opcional sobre formato genérico)
  Paso 3a — PreDedupSanitizer             (deja los CSV listos para el Deduplicador, sin inventar metadatos)
  Paso 3b — Deduplicate                   (detección de duplicados sobre las copias del sanitizer)
  Paso 3c — ErrorReview[Deduplicate]      (HITL: CSV rechazado o falla del servicio)
  Paso 4  — MetadataReconciliation        (filtrado y join con metadatos originales)

Topología:
  START
    ├─ (crosswalk LLM) → GenerateSourceCrosswalkConfig → MapSourceToGeneric ──┐
    └─ (pdf minio)     → BypassSourceCrosswalk ───────────────────────────────┴→ EnrichmentSubgraph → MapSediciToGeneric → Deduplicate → MetadataReconciliation → END

  Separador a validar: GenerateSourceCrosswalkConfig → SeparatorRegexReview → FinalizeSourceCrosswalkConfig → MapSourceToGeneric
                       (regex nuevo, o separador que no se pudo resolver)      └─ si el reintento cambia el separador → SeparatorRegexReview
  Servicio caído o job fallido en los nodos con crosswalk (Generate/Finalize, MapSourceToGeneric, MapSediciToGeneric):
                       <nodo> → ErrorReview[<nodo>] ─reintentar→ <nodo> · abort→ END
  Error de dedup:      Deduplicate ─(router de escalamiento)→ ErrorReview[Deduplicate]
                                            ─CSV manual / reintentar más tarde→ Deduplicate · abort→ END
  Error fatal (credenciales, pedido inválido) → END: el gate de la fase lo cierra.

No hay un agente de recuperación: los rechazos del Deduplicador son de forma y
los previene el PreDedupSanitizer, que replica las reglas del backend
(ver docs/manejo_errores/analisis_errores_deduplicador_csv_reales.md).

Los HITL van en nodos propios: el LLM corre antes y su resultado queda en el
checkpoint, así que al reanudar no se vuelve a ejecutar (H3).

Una finalización (`termination`) de cualquier nodo corta el subgrafo hacia END,
donde el gate de la fase la lee (H4).
"""

import asyncio
import shutil

from langgraph.graph import END, START, StateGraph
from langsmith import traceable

from packages.bulk_import.errors.escalation import error_destinations, make_error_router
from packages.bulk_import.errors.wiring import add_error_edges, add_error_review, add_node
from packages.bulk_import.state import State
from packages.bulk_import.nodes.source_to_generic.node import (
    finalize_source_crosswalk_config,
    generate_source_crosswalk_config,
    review_separator_regex,
)
from packages.bulk_import.nodes.pipeline_nodes import (
    deduplicate,
    map_sedici_to_generic,
    map_source_to_generic,
    metadata_reconciliation,
)
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer
from packages.bulk_import.nodes.dedup_review import DEDUP_REVIEW_OPTIONS, dedup_rejection_presenter
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph


_SOURCE_CONFIG_NODES = ("GenerateSourceCrosswalkConfig", "FinalizeSourceCrosswalkConfig")


def route_source_crosswalk(state: State) -> str:
    """Decide si se requiere generar un crosswalk mediante LLM para la fuente."""
    if state.get("input_source_type") == "pdf_minio":
        return "BypassSourceCrosswalk"
    return "GenerateSourceCrosswalkConfig"


def make_source_config_router(node: str):
    """
    Salida de un nodo que arma el config de la fuente (`GenerateSourceCrosswalkConfig` o
    `FinalizeSourceCrosswalkConfig`): una finalización o un error abierto siguen el router de
    escalamiento; un borrador pendiente va a la validación humana del separador (H3).
    """
    route_error = make_error_router(node, _NEXT_AFTER_SOURCE_CONFIG)

    def route(state: State) -> str:
        target = route_error(state)
        if target == _NEXT_AFTER_SOURCE_CONFIG and state.get("source_crosswalk_draft"):
            return "SeparatorRegexReview"
        return target

    route.__name__ = f"route_source_config_{node}"
    return route


_NEXT_AFTER_SOURCE_CONFIG = "MapSourceToGeneric"
route_post_source_crosswalk = make_source_config_router("GenerateSourceCrosswalkConfig")


@traceable(name="BypassSourceCrosswalk", run_type="chain")
async def bypass_source_crosswalk(state: State) -> dict:
    """Nodo puente: Si el CSV ya está en formato genérico, simplemente lo copia."""
    source_path = state.get("curated_csv_path") or state["source_csv_path"]
    await asyncio.to_thread(shutil.copy, source_path, state["generic_source_csv_path"])
    return {}


async def build_crosswalk_dedup_subgraph():
    """
    Construye y compila el subgrafo de crosswalk y deduplicación con enriquecimiento,
    sanitización preventiva y revisión humana de los errores de deduplicación.

    Cada nodo hoja recibe la `RetryPolicy` y el `error_handler` de su perfil
    (`add_node`), y los nodos que pueden fallar salen por el router de
    escalamiento (`add_error_edges`).

    Returns:
        Grafo compilado listo para ser añadido como nodo al grafo principal.
    """
    enrichment_sg = await build_enrichment_subgraph()

    graph = StateGraph(State)

    add_node(graph, "GenerateSourceCrosswalkConfig", generate_source_crosswalk_config)
    add_node(graph, "SeparatorRegexReview",          review_separator_regex,
             destinations=review_separator_regex.destinations())
    add_node(graph, "FinalizeSourceCrosswalkConfig", finalize_source_crosswalk_config)
    add_node(graph, "MapSourceToGeneric",            map_source_to_generic)
    add_node(graph, "BypassSourceCrosswalk",         bypass_source_crosswalk)
    add_node(graph, "EnrichmentSubgraph",            enrichment_sg)  # subgrafo: sin handler propio (D27)
    add_node(graph, "MapSediciToGeneric",            map_sedici_to_generic)
    add_node(graph, "PreDedupSanitizer",             pre_dedup_sanitizer)
    add_node(graph, "Deduplicate",                   deduplicate)
    add_node(graph, "MetadataReconciliation",        metadata_reconciliation)
    add_error_review(
        graph, "Deduplicate", options=DEDUP_REVIEW_OPTIONS, presenters={"dedup_rejection": dedup_rejection_presenter},
    )

    # Crosswalk caído o job fallido: reintentar más tarde o abortar (H6, D12)
    for node in (*_SOURCE_CONFIG_NODES, "MapSourceToGeneric", "MapSediciToGeneric"):
        add_error_review(graph, node)

    # Rutas Condicionales para el flujo de la fuente
    graph.add_conditional_edges(START, route_source_crosswalk, {
        "GenerateSourceCrosswalkConfig": "GenerateSourceCrosswalkConfig",
        "BypassSourceCrosswalk": "BypassSourceCrosswalk"
    })

    # Separador a validar: revisión humana en un nodo aparte (H3). También puede hacer falta después de
    # Finalize, si el reintento de la validación cambió la columna de autores o de temas
    for node in _SOURCE_CONFIG_NODES:
        graph.add_conditional_edges(
            node, make_source_config_router(node),
            ["SeparatorRegexReview", *error_destinations(node, _NEXT_AFTER_SOURCE_CONFIG)],
        )

    # Ambas rutas de la fuente generan generic_source.csv y pasan por EnrichmentSubgraph
    add_error_edges(graph, "MapSourceToGeneric", "EnrichmentSubgraph")
    graph.add_edge("BypassSourceCrosswalk", "EnrichmentSubgraph")

    # Tras procesar y enriquecer la fuente, se mapea SEDICI
    add_error_edges(graph, "EnrichmentSubgraph", "MapSediciToGeneric")

    # Capa preventiva: sanitiza generic_source antes de la deduplicación.
    # Un lote vacío (empty_batch) o un CSV ilegible no llegan al deduplicador.
    add_error_edges(graph, "MapSediciToGeneric", "PreDedupSanitizer")
    add_error_edges(graph, "PreDedupSanitizer", "Deduplicate")

    # Escalamiento post-deduplicación: ErrorReview (N2) o END. La revisión elige su
    # destino con Command(goto) según la opción (D21): no tiene aristas de salida.
    add_error_edges(graph, "Deduplicate", "MetadataReconciliation")

    graph.add_edge("MetadataReconciliation", END)

    return graph.compile(name="CrosswalkDedupSubgraph")
