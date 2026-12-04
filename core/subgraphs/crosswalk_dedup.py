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
  Paso 3d — DedupHumanReview              (HITL, si la recuperación no resolvió el error)
  Paso 4  — MetadataReconciliation        (filtrado y join con metadatos originales)

Topología:
  START
    ├─ (crosswalk LLM) → GenerateSourceCrosswalkConfig → MapSourceToGeneric ──┐
    └─ (pdf minio)     → BypassSourceCrosswalk ───────────────────────────────┴→ EnrichmentSubgraph → MapSediciToGeneric → Deduplicate → MetadataReconciliation → END

  Regex desconocido:   GenerateSourceCrosswalkConfig → SeparatorRegexReview → FinalizeSourceCrosswalkConfig → MapSourceToGeneric
  Error de dedup:      Deduplicate → DedupRecoveryNode ─reparado→ Deduplicate
                                            └─ no reparado → DedupHumanReview ─accept / CSV manual→ Deduplicate · abort→ END

Los HITL van en nodos propios: el LLM corre antes y su resultado queda en el
checkpoint, así que al reanudar no se vuelve a ejecutar (H3).

Una finalización (`termination`) de cualquier nodo corta el subgrafo hacia END,
donde el gate de la fase la lee (H4).
"""

import shutil

from langgraph.graph import END, START, StateGraph
from langsmith import traceable

from core.errors.escalation import error_destinations, make_error_router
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
from core.agent.dedup_recovery.agent import dedup_human_review, dedup_recovery_node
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


def route_post_deduplicate(state: State) -> str:
    """
    Evalúa el resultado de la deduplicación.
    Si falló y aún no superó el reintento permitido (1), encamina a recuperación reactiva.
    """
    if state.get("termination"):
        return END
    if state.get("node_errors", {}).get("Deduplicate"):
        if state.get("dedup_retry_count", 0) < 1:
            return "DedupRecoveryNode"
        return END
    return "MetadataReconciliation"


def route_post_recovery_attempt(state: State) -> str:
    """
    Evalúa el resultado del agente de recuperación.
    Si la autorreparación subsanó la anomalía, reintenta Deduplicate; caso contrario, deriva al operador.
    """
    if not state.get("node_errors", {}).get("Deduplicate"):
        return "Deduplicate"
    return "DedupHumanReview"


def route_post_recovery(state: State) -> str:
    """
    Evalúa la decisión del operador en DedupHumanReview.
    Si la anomalía fue subsanada, reintenta Deduplicate; caso contrario, finaliza.
    """
    if state.get("termination"):
        return END
    if not state.get("node_errors", {}).get("Deduplicate"):
        return "Deduplicate"
    return END


@traceable(name="BypassSourceCrosswalk", run_type="chain")
async def bypass_source_crosswalk(state: State) -> dict:
    """Nodo puente: Si el CSV ya está en formato genérico, simplemente lo copia."""
    source_path = state.get("curated_csv_path") or state["source_csv_path"]
    shutil.copy(source_path, state["generic_source_csv_path"])
    return {}


async def build_crosswalk_dedup_subgraph():
    """
    Construye y compila el subgrafo de crosswalk y deduplicación con enriquecimiento,
    sanitización preventiva y recuperación reactiva con memoria episódica.

    Returns:
        Grafo compilado listo para ser añadido como nodo al grafo principal.
    """
    enrichment_sg = await build_enrichment_subgraph()

    graph = StateGraph(State)

    graph.add_node("GenerateSourceCrosswalkConfig", generate_source_crosswalk_config)
    graph.add_node("SeparatorRegexReview",          review_separator_regex)
    graph.add_node("FinalizeSourceCrosswalkConfig", finalize_source_crosswalk_config)
    graph.add_node("MapSourceToGeneric",            map_source_to_generic)
    graph.add_node("BypassSourceCrosswalk",         bypass_source_crosswalk)
    graph.add_node("EnrichmentSubgraph",            enrichment_sg)
    graph.add_node("MapSediciToGeneric",            map_sedici_to_generic)
    graph.add_node("PreDedupSanitizer",             pre_dedup_sanitizer)
    graph.add_node("Deduplicate",                   deduplicate)
    graph.add_node("DedupRecoveryNode",             dedup_recovery_node)
    graph.add_node("DedupHumanReview",              dedup_human_review)
    graph.add_node("MetadataReconciliation",        metadata_reconciliation)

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
    graph.add_edge("SeparatorRegexReview",          "FinalizeSourceCrosswalkConfig")
    graph.add_conditional_edges(
        "FinalizeSourceCrosswalkConfig",
        make_error_router("FinalizeSourceCrosswalkConfig", "MapSourceToGeneric"),
        error_destinations("FinalizeSourceCrosswalkConfig", "MapSourceToGeneric"),
    )

    # Ambas rutas de la fuente generan generic_source.csv y pasan por EnrichmentSubgraph
    graph.add_edge("MapSourceToGeneric",    "EnrichmentSubgraph")
    graph.add_edge("BypassSourceCrosswalk", "EnrichmentSubgraph")

    # Tras procesar y enriquecer la fuente, se mapea SEDICI
    graph.add_conditional_edges(
        "EnrichmentSubgraph",
        make_error_router("EnrichmentSubgraph", "MapSediciToGeneric"),
        error_destinations("EnrichmentSubgraph", "MapSediciToGeneric"),
    )
    
    # Capa preventiva: sanitiza generic_source antes de la deduplicación
    graph.add_edge("MapSediciToGeneric",    "PreDedupSanitizer")
    # Un lote vacío (empty_batch) o un CSV ilegible no llegan al deduplicador
    graph.add_conditional_edges(
        "PreDedupSanitizer",
        make_error_router("PreDedupSanitizer", "Deduplicate"),
        error_destinations("PreDedupSanitizer", "Deduplicate"),
    )

    # Borde condicional reactivo post-deduplicación
    graph.add_conditional_edges(
        "Deduplicate",
        route_post_deduplicate,
        {
            "MetadataReconciliation": "MetadataReconciliation",
            "DedupRecoveryNode":      "DedupRecoveryNode",
            END:                      END,
        },
    )

    # Borde condicional post-recuperación (reintento o revisión humana, en un nodo aparte: H3)
    graph.add_conditional_edges(
        "DedupRecoveryNode",
        route_post_recovery_attempt,
        {
            "Deduplicate":      "Deduplicate",
            "DedupHumanReview": "DedupHumanReview",
        },
    )

    # Borde condicional post-revisión humana (reintento o abortar)
    graph.add_conditional_edges(
        "DedupHumanReview",
        route_post_recovery,
        {
            "Deduplicate": "Deduplicate",
            END:           END,
        },
    )

    graph.add_edge("MetadataReconciliation", END)

    return graph.compile(name="CrosswalkDedupSubgraph")
