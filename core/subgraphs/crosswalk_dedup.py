"""
Subgrafo de Crosswalk y Deduplicación.

Encapsula los pasos 1 a 4 del pipeline:
  Paso 1  — GenerateSourceCrosswalkConfig (agente LLM, si no viene de PDFs)
  Paso 1a — SeparatorRegexReview          (HITL, solo si el agente propone un regex desconocido)
  Paso 1b — FinalizeSourceCrosswalkConfig (guarda y valida el config tras el HITL)
  Paso 2a — MapSourceToGeneric            (crosswalk fuente → genérico)
  Paso 2b — MapSediciToGeneric            (crosswalk SEDICI → genérico, paralelo)
  Paso 2c — EnrichmentSubgraph            (enriquecimiento opcional sobre formato genérico)
  Paso 3a — PreDedupSanitizer             (sanitización sobre genéricos enriquecidos)
  Paso 3b — Deduplicate                   (detección de duplicados sobre genéricos enriquecidos)
  Paso 3c — DedupRecoveryNode             (recuperación reactiva de errores de deduplicación)
  Paso 3d — ErrorReview[Deduplicate]      (HITL, si la recuperación no resolvió el error)
  Paso 4  — MetadataReconciliation        (filtrado y join con metadatos originales)

Topología:
  START
    ├─ (crosswalk LLM) → GenerateSourceCrosswalkConfig → MapSourceToGeneric ──┐
    └─ (pdf minio)     → BypassSourceCrosswalk ───────────────────────────────┴→ EnrichmentSubgraph → MapSediciToGeneric → Deduplicate → MetadataReconciliation → END

  Regex desconocido:   GenerateSourceCrosswalkConfig → SeparatorRegexReview → FinalizeSourceCrosswalkConfig → MapSourceToGeneric
  Error de dedup:      Deduplicate ─(router de escalamiento)→ DedupRecoveryNode ─reparado→ Deduplicate
                                            └─ no reparado → ErrorReview[Deduplicate] ─accept / CSV manual→ Deduplicate · abort→ END

Los HITL van en nodos propios: el LLM corre antes y su resultado queda en el
checkpoint, así que al reanudar no se vuelve a ejecutar (H3).

Una finalización (`termination`) de cualquier nodo corta el subgrafo hacia END,
donde el gate de la fase la lee (H4).
"""

import asyncio
import shutil

from langgraph.graph import END, START, StateGraph
from langsmith import traceable

from core.errors.wiring import add_error_edges, add_error_review, add_node
from core.state import State
from core.nodes.source_to_generic.node import (
    finalize_source_crosswalk_config,
    generate_source_crosswalk_config,
    review_separator_regex,
)
from core.nodes.pipeline_nodes import (
    deduplicate,
    map_sedici_to_generic,
    map_source_to_generic,
    metadata_reconciliation,
)
from core.nodes.sanitizer_node import pre_dedup_sanitizer
from core.agent.dedup_recovery.agent import DEDUP_REVIEW_OPTIONS, dedup_recovery_node, dedup_recovery_presenter
from core.errors.profiles import review_node_name
from core.subgraphs.enrichment import build_enrichment_subgraph


def route_source_crosswalk(state: State) -> str:
    """Decide si se requiere generar un crosswalk mediante LLM para la fuente."""
    if state.get("input_source_type") == "pdf_minio":
        return "BypassSourceCrosswalk"
    return "GenerateSourceCrosswalkConfig"


def route_post_source_crosswalk(state: State) -> str:
    """Si quedó un borrador pendiente (regex desconocido), pasa por la validación humana."""
    if state.get("termination"):
        return END
    if state.get("source_crosswalk_draft"):
        return "SeparatorRegexReview"
    return "MapSourceToGeneric"


def route_post_recovery_attempt(state: State) -> str:
    """
    Evalúa el resultado del agente de recuperación.
    Si la autorreparación subsanó la anomalía, reintenta Deduplicate; caso contrario, deriva al operador.
    """
    if not state.get("node_errors", {}).get("Deduplicate"):
        return "Deduplicate"
    return review_node_name("Deduplicate")


@traceable(name="BypassSourceCrosswalk", run_type="chain")
async def bypass_source_crosswalk(state: State) -> dict:
    """Nodo puente: Si el CSV ya está en formato genérico, simplemente lo copia."""
    source_path = state.get("curated_csv_path") or state["source_csv_path"]
    await asyncio.to_thread(shutil.copy, source_path, state["generic_source_csv_path"])
    return {}


async def build_crosswalk_dedup_subgraph():
    """
    Construye y compila el subgrafo de crosswalk y deduplicación con enriquecimiento,
    sanitización preventiva y recuperación reactiva con memoria episódica.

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
    add_node(graph, "DedupRecoveryNode",             dedup_recovery_node)
    add_node(graph, "MetadataReconciliation",        metadata_reconciliation)
    dedup_review = add_error_review(
        graph, "Deduplicate", options=DEDUP_REVIEW_OPTIONS, presenters={"dedup_recovery": dedup_recovery_presenter},
    )

    # Rutas Condicionales para el flujo de la fuente
    graph.add_conditional_edges(START, route_source_crosswalk, {
        "GenerateSourceCrosswalkConfig": "GenerateSourceCrosswalkConfig",
        "BypassSourceCrosswalk": "BypassSourceCrosswalk"
    })

    # Regex desconocido: validación humana en un nodo aparte (H3)
    graph.add_conditional_edges("GenerateSourceCrosswalkConfig", route_post_source_crosswalk, {
        "SeparatorRegexReview": "SeparatorRegexReview",
        "MapSourceToGeneric": "MapSourceToGeneric",
        END: END,
    })
    add_error_edges(graph, "FinalizeSourceCrosswalkConfig", "MapSourceToGeneric")

    # Ambas rutas de la fuente generan generic_source.csv y pasan por EnrichmentSubgraph
    add_error_edges(graph, "MapSourceToGeneric", "EnrichmentSubgraph")
    graph.add_edge("BypassSourceCrosswalk", "EnrichmentSubgraph")

    # Tras procesar y enriquecer la fuente, se mapea SEDICI
    add_error_edges(graph, "EnrichmentSubgraph", "MapSediciToGeneric")

    # Capa preventiva: sanitiza generic_source antes de la deduplicación.
    # Un lote vacío (empty_batch) o un CSV ilegible no llegan al deduplicador.
    add_error_edges(graph, "MapSediciToGeneric", "PreDedupSanitizer")
    add_error_edges(graph, "PreDedupSanitizer", "Deduplicate")

    # Escalamiento post-deduplicación: agente (N1) con presupuesto → ErrorReview (N2) → END
    add_error_edges(graph, "Deduplicate", "MetadataReconciliation")

    # Borde condicional post-recuperación (reintento o revisión humana, en un nodo aparte: H3).
    # La revisión elige su destino con Command(goto) según la opción (D21): no tiene aristas de salida.
    graph.add_conditional_edges(
        "DedupRecoveryNode",
        route_post_recovery_attempt,
        {
            "Deduplicate":          "Deduplicate",
            dedup_review.node_name: dedup_review.node_name,
        },
    )

    graph.add_edge("MetadataReconciliation", END)

    return graph.compile(name="CrosswalkDedupSubgraph")
