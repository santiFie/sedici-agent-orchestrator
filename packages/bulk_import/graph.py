"""
Punto de entrada del grafo LangGraph del pipeline de importación a SEDICI.

Ensambla el grafo principal componiendo los subgrafos especializados
en una secuencia lineal de fases. Cada subgrafo encapsula una responsabilidad
bien definida y puede ser testeado e invocado de forma independiente.

Pipeline:
  START
    → SetupWorkspace         (inicialización del workspace y paths)
    → IngestSubgraph         (normaliza la fuente: CSV directo o PDFs en MinIO)
    → [gate]
    → CrosswalkDedupSubgraph (crosswalk + enriquecimiento opcional pre-dedup + deduplicación + reconciliación)
    → [gate]
    → ExportSubgraph         (SAF + validación del destino + dry-run + aprobación + importación a DSpace)
    → FinalizePipeline       (fija pipeline_status según la finalización)
  END

Cada [gate] corta hacia FinalizePipeline si la fase dejó una finalización
(state["termination"]) o errores sin resolver en state["node_errors"].
El END de un subgrafo no es el END del pipeline: sin el gate, el grafo
padre continuaría a la fase siguiente (hallazgo H1).

Fuentes de entrada soportadas (via state["input_source_type"]):
  - "csv":       state["source_csv_path"] ya contiene el CSV listo.
  - "pdf_minio": PDFs almacenados en MinIO; el IngestSubgraph los procesa
                 y genera el CSV automáticamente.

Enriquecimiento opcional (via state["enrichment_enabled"]):
  - False (default): omite consultas a APIs externas.
  - True:            consulta Crossref / OpenAlex / DOI Negotiation / OpenLibrary
                     sobre el CSV genérico antes de la deduplicación.
"""

import asyncio
import logging
import inspect
from typing import Any

from langgraph.graph import END, START, StateGraph

from packages.bulk_import.nodes.setup_node import setup_workspace
from packages.bulk_import.subgraphs.crosswalk_dedup import build_crosswalk_dedup_subgraph
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph
from packages.bulk_import.subgraphs.export import build_export_subgraph
from packages.bulk_import.subgraphs.gates import make_phase_gate
from packages.bulk_import.subgraphs.ingest import build_ingest_subgraph

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Re-exportaciones: mantienen compatibilidad con tests e importaciones existentes
# ---------------------------------------------------------------------------
from packages.bulk_import.state import State  # noqa: F401
from packages.bulk_import.errors.contract import merge_node_errors
from packages.bulk_import.nodes.source_to_generic.node import (  # noqa: F401
    finalize_source_crosswalk_config,
    generate_source_crosswalk_config,
)
from packages.bulk_import.nodes.target_crosswalk_agent.node import (
    generate_sedici_target_crosswalk_config,
)

# Re-exportaciones de nodos del pipeline
# Los módulos fuente están en packages/bulk_import/nodes/*_node(s).py
from packages.bulk_import.nodes.setup_node import setup_workspace                                 # noqa: F401
from packages.bulk_import.nodes.crosswalk_nodes import (                                           # noqa: F401
    map_source_to_generic,
    map_sedici_to_generic,
    map_to_sedici_format,
)
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer                        # noqa: F401
from packages.bulk_import.nodes.dedup_node import deduplicate                                      # noqa: F401
from packages.bulk_import.nodes.reconciliation_node import metadata_reconciliation                 # noqa: F401
from packages.bulk_import.nodes.correction_node import metadata_corrections                        # noqa: F401
from packages.bulk_import.nodes.saf_node import generate_saf_to_import                            # noqa: F401
from packages.bulk_import.nodes.dspace_target_node import validate_dspace_target                  # noqa: F401
from packages.bulk_import.nodes.import_node import dry_run_import, import_to_dspace               # noqa: F401
from packages.bulk_import.nodes.termination_node import finalize_pipeline                         # noqa: F401


# ---------------------------------------------------------------------------
# Registro ordenado de fases del pipeline (para tests y scripts de evaluación)
# ---------------------------------------------------------------------------

PIPELINE_STEPS: list[tuple[str, str]] = [
    ("Paso 0 - SetupWorkspace",                "SetupWorkspace"),
    ("Paso 1 - GenerateSourceCrosswalkConfig", "GenerateSourceCrosswalkConfig"),
    ("Paso 1b - FinalizeSourceCrosswalkConfig", "FinalizeSourceCrosswalkConfig"),
    ("Paso 2a - MapSourceToGeneric",           "MapSourceToGeneric"),
    ("Paso 2b - MapSediciToGeneric",           "MapSediciToGeneric"),
    ("Paso 2c - PreDedupSanitizer",            "PreDedupSanitizer"),
    ("Paso 3 - Deduplicate",                   "Deduplicate"),
    ("Paso 4 - MetadataReconciliation",        "MetadataReconciliation"),
    ("Paso 4b - GenerateSediciTargetConfig",   "GenerateSediciTargetConfig"),
    ("Paso 5 - MapToSediciFormat",             "MapToSediciFormat"),
    ("Paso 6 - MetadataCorrections",           "MetadataCorrections"),
    ("Paso 7 - GenerateSafToImport",           "GenerateSafToImport"),
    ("Paso 8a - ValidateDspaceTarget",         "ValidateDspaceTarget"),
    ("Paso 8b - DryRunImport",                 "DryRunImport"),
    ("Paso 8c - ImportToDspace",               "ImportToDspace"),
    ("Paso 9 - FinalizePipeline",              "FinalizePipeline"),
]
"""
Registro ordenado de los pasos individuales del pipeline con su nombre
legible y el nombre del nodo. Se usa en tests y scripts de evaluación
para ejecutar el pipeline hasta un punto determinado via
``run_pipeline_until_step``.

Los nodos de HITL (SeparatorRegexReview, ApproveImport y los ErrorReview[<nodo>])
no figuran: llaman a ``interrupt()``, que solo funciona dentro de
un grafo compilado. Por eso, ejecutar paso a paso hasta ImportToDspace importa
**sin pedir aprobación**; para validar sin importar, detenerse en DryRunImport.
Del mismo modo, FinalizeSourceCrosswalkConfig usa un regex desconocido sin
validación humana (y sin guardarlo como conocido).

El paso a paso tampoco maneja errores (D23): no ejecuta la ``RetryPolicy``, el
``error_handler``, el router de escalamiento ni los ``ErrorReview``. Corta cuando
un nodo deja un error abierto en ``node_errors[<nodo>]``, cuando hay una
``termination`` o cuando un nodo lanza una excepción (incluidas las que en el
grafo compilado clasificaría el ``error_handler``).
"""


_NODE_FUNCTIONS: dict[str, callable] = {
    "SetupWorkspace":                setup_workspace,
    "GenerateSourceCrosswalkConfig": generate_source_crosswalk_config,
    "FinalizeSourceCrosswalkConfig": finalize_source_crosswalk_config,
    "MapSourceToGeneric":            map_source_to_generic,
    "MapSediciToGeneric":            map_sedici_to_generic,
    "PreDedupSanitizer":             pre_dedup_sanitizer,
    "Deduplicate":                   deduplicate,
    "MetadataReconciliation":        metadata_reconciliation,
    "GenerateSediciTargetConfig":    generate_sedici_target_crosswalk_config,
    "MapToSediciFormat":             map_to_sedici_format,
    "MetadataCorrections":           metadata_corrections,
    "GenerateSafToImport":           generate_saf_to_import,
    "ValidateDspaceTarget":          validate_dspace_target,
    "DryRunImport":                  dry_run_import,
    "ImportToDspace":                import_to_dspace,
    "FinalizePipeline":              finalize_pipeline,
}
"""
Mapeo de nombre de nodo a la función que lo implementa.
Se utiliza para la ejecución secuencial paso a paso en tests
de evaluación.
"""


def get_step_node_names() -> list[str]:
    """Devuelve la lista ordenada de nombres de nodos del pipeline."""
    return [node_name for _, node_name in PIPELINE_STEPS]


def get_step_label(node_name: str) -> str:
    """Devuelve la etiqueta legible de una fase dado su nombre de nodo."""
    for label, name in PIPELINE_STEPS:
        if name == node_name:
            return label
    return node_name


def run_pipeline_until_step(state: dict, stop_after: str) -> dict[str, dict]:
    """
    Versión síncrona de `arun_pipeline_until_step`, para scripts y tests sync.

    Usa `asyncio.run`, así que no se puede llamar con un event loop corriendo
    en el mismo hilo: desde código async, usar `arun_pipeline_until_step`.
    """
    return asyncio.run(arun_pipeline_until_step(state, stop_after))


async def arun_pipeline_until_step(state: dict, stop_after: str) -> dict[str, dict]:
    """
    Ejecuta el pipeline secuencialmente hasta el paso indicado (inclusive).

    A diferencia de compilar un subgrafo, esta función ejecuta las funciones
    de los nodos directamente en orden, lo cual es más simple y predecible
    para tests de evaluación. Los nodos pueden ser sync o async: si un nodo
    devuelve una corrutina, se espera su resultado.

    Args:
        state:      diccionario con el estado inicial del pipeline.
        stop_after: nombre del nodo en el que se detiene (inclusive).
                    Debe coincidir con una clave de PIPELINE_STEPS.

    Returns:
        Diccionario ``{nombre_nodo: resultado_dict}`` con el resultado
        devuelto por cada nodo ejecutado. Si un nodo lanza una excepción,
        se captura y se almacena en la clave ``"__error__"`` del resultado.

    Raises:
        ValueError: si *stop_after* no es un nombre de nodo válido.
    """
    ordered_nodes = get_step_node_names()
    if stop_after not in ordered_nodes:
        valid = ", ".join(ordered_nodes)
        raise ValueError(
            f"Paso '{stop_after}' no reconocido. Valores válidos: {valid}"
        )

    results: dict[str, dict] = {}
    for node_name in ordered_nodes:
        fn = _NODE_FUNCTIONS[node_name]
        try:
            result = fn(state)
            if inspect.isawaitable(result):
                result = await result
            # El reintento de la Fase 4 puede dejar otro borrador para SeparatorRegexReview. Sin HITL se usa
            # el separador propuesto: una segunda corrida alcanza, porque ese borrador ya usó su reintento
            if node_name == "FinalizeSourceCrosswalkConfig" and (result or {}).get("source_crosswalk_draft"):
                state.update(result)
                result = await fn(state)
            results[node_name] = result if isinstance(result, dict) else {}
            if isinstance(result, dict):
                # node_errors se combina por clave, como lo hace su reducer en el grafo compilado
                if "node_errors" in result:
                    result = {**result, "node_errors": merge_node_errors(state.get("node_errors"), result["node_errors"])}
                state.update(result)

            node_err = state.get("node_errors", {}).get(node_name)
            if node_err:
                logger.error("[run_pipeline_until_step] El nodo '%s' reportó un error funcional: %s", node_name, node_err)
                results[node_name]["__error__"] = node_err
                break

            # Una finalización también corta: el paso a paso no puede resolver el HITL que la atendería (D23)
            stop_reason = state.get("termination")
            if stop_reason:
                logger.warning("[run_pipeline_until_step] El nodo '%s' detuvo el pipeline: %s", node_name, stop_reason)
                results[node_name]["__error__"] = str(stop_reason)
                break
        except Exception as exc:
            logger.exception("[run_pipeline_until_step] Error ejecutando el nodo '%s': %r", node_name, exc)
            results[node_name] = {"__error__": repr(exc)}
            break

        if node_name == stop_after:
            break

    return results


# ---------------------------------------------------------------------------
# Construcción del grafo principal
# ---------------------------------------------------------------------------

async def create_graph(persistence_saver):
    """
    Crea el grafo principal del pipeline de importación en masa.

    Compila los subgrafos especializados y los compone en una
    secuencia lineal de fases: Ingestión, Crosswalk con Enriquecimiento
    pre-deduplicación, y Exportación final a DSpace. Entre fases, un gate
    corta hacia FinalizePipeline si la fase anterior no terminó bien.

    Es el punto de entrada para correr el pipeline fuera de LangGraph Server (H10, D-F):

      - Desarrollo (LangGraph Studio, `langgraph dev`): `langgraph.json` carga `graph`, que
        `load_graph()` compila sin checkpointer; el servidor inyecta su propia persistencia.
      - Producción (worker de la plataforma, sin servidor de LangGraph): el worker llama a
        `create_graph(checkpointer)` con un `AsyncPostgresSaver` e invoca y reanuda cada lote
        con el mismo `thread_id` (`Command(resume=...)` para responder un HITL).

    Sin checkpointer, el grafo se pausa en el primer `interrupt()` (cualquier HITL:
    `ErrorReview`, `ApproveImport`, `SeparatorRegexReview`) pero no se puede reanudar:
    `Command(resume=...)` lanza `RuntimeError`, porque el estado pausado no se guardó en
    ningún lado. Los subgrafos se compilan sin checkpointer propio y heredan el del grafo padre.

    Args:
        persistence_saver: Checkpointer de LangGraph para persistencia de estado
            (None solo cuando lo inyecta LangGraph Server).

    Returns:
        Grafo compilado listo para ser invocado o expuesto en LangGraph Studio.
    """
    # Compilar subgrafos de forma paralela
    ingest_sg, crosswalk_dedup_sg, export_sg = await asyncio.gather(
        build_ingest_subgraph(),
        build_crosswalk_dedup_subgraph(),
        build_export_subgraph(),
    )

    graph = StateGraph(State)

    # ── Nodos ──────────────────────────────────────────────────────────────
    graph.add_node("SetupWorkspace",        setup_workspace)
    graph.add_node("IngestSubgraph",        ingest_sg)
    graph.add_node("CrosswalkDedupSubgraph",crosswalk_dedup_sg)
    graph.add_node("ExportSubgraph",        export_sg)
    graph.add_node("FinalizePipeline",      finalize_pipeline)

    # ── Aristas (secuencia lineal de fases con gates entre ellas) ──────────
    graph.add_edge(START,                   "SetupWorkspace")
    graph.add_edge("SetupWorkspace",        "IngestSubgraph")
    graph.add_conditional_edges(
        "IngestSubgraph",
        make_phase_gate("CrosswalkDedupSubgraph", stop_node="FinalizePipeline"),
        ["CrosswalkDedupSubgraph", "FinalizePipeline"],
    )
    graph.add_conditional_edges(
        "CrosswalkDedupSubgraph",
        make_phase_gate("ExportSubgraph", stop_node="FinalizePipeline"),
        ["ExportSubgraph", "FinalizePipeline"],
    )
    graph.add_edge("ExportSubgraph",        "FinalizePipeline")
    graph.add_edge("FinalizePipeline",      END)

    return graph.compile(
        checkpointer=persistence_saver,
        name="ImportPipelineGraph",
    )


# ---------------------------------------------------------------------------
# Helpers para carga sincrónica (compatibilidad con LangGraph Studio)
# ---------------------------------------------------------------------------

def _get_graph(persistence_saver=None):
    """Carga el grafo de forma sincrónica usando un event loop."""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    return loop.run_until_complete(create_graph(persistence_saver))


def load_graph():
    """
    Grafo principal sin checkpointer, para LangGraph Server/Studio, que inyecta la persistencia.

    Fuera del servidor no sirve para correr un lote con HITL: usar `create_graph(checkpointer)`.
    """
    try:
        return _get_graph(None)
    except Exception as exc:
        raise RuntimeError(f"No se pudo crear el grafo del pipeline: {exc}") from exc


graph = load_graph()