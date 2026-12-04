"""
Subgrafo de Exportación.

Encapsula los pasos 4b a 8 del pipeline original:
  Paso 4b — GenerateSediciTargetConfig (config de crosswalk hacia SEDICI)
  Paso 5  — MapToSediciFormat          (crosswalk → formato final SEDICI)
  Paso 6  — MetadataCorrections        (correcciones programáticas por repositorio)
  Paso 7  — GenerateSafToImport        (generación del Simple Archive Format)
  Paso 8  — ValidateDspaceTarget, DryRunImport, ApproveImport e ImportToDspace

La importación es una tarea *pivot* (hallazgo H2): antes de ejecutarla se
validan las credenciales y la colección, se hace un dry-run y se pide la
aprobación del operador. Cualquier finalización (`termination`) corta hacia
el END del subgrafo; el FinalizePipeline del grafo padre fija el estado final.

Topología:
  START → GenerateSediciTargetConfig → MapToSediciFormat → MetadataCorrections
       → GenerateSafToImport → ValidateDspaceTarget
  ValidateDspaceTarget ─┬─ ok ────────────────→ DryRunImport
                        ├─ error del destino ─→ DspaceTargetReview ─┬─ retry / colección → ValidateDspaceTarget
                        └─ termination ───────→ END                 └─ abort ────────────→ END
  DryRunImport ─┬─ ok ─────→ ApproveImport ─┬─ aprueba → ImportToDspace → END
                ├─ 401/403 → DspaceTargetReview └─ rechaza → END
                └─ termination → END
"""

from langgraph.graph import END, START, StateGraph

from core.errors.escalation import error_destinations, make_error_router
from core.state import State
from core.nodes.target_crosswalk_agent import generate_sedici_target_crosswalk_config
from core.nodes.dspace_target_node import review_dspace_target, validate_dspace_target
from core.nodes.import_node import approve_import, dry_run_import
from core.nodes.pipeline_nodes import (
    generate_saf_to_import,
    import_to_dspace,
    map_to_sedici_format,
    metadata_corrections,
)


def route_dspace_check(next_node: str):
    """
    Router de ValidateDspaceTarget y DryRunImport.

    Una finalización corta a END, un error del destino va al HITL de
    DspaceTargetReview y, si no hay ninguno, se continúa a `next_node`.
    """
    def route(state: State) -> str:
        if state.get("termination"):
            return END
        if state.get("dspace_target_error"):
            return "DspaceTargetReview"
        return next_node

    return route


def route_unless_terminated(next_node: str):
    """Router de los HITL: una finalización (aborto) corta a END; si no, sigue a `next_node`."""
    def route(state: State) -> str:
        return END if state.get("termination") else next_node

    return route


async def build_export_subgraph(checkpointer=None):
    """
    Construye y compila el subgrafo de exportación e importación a DSpace.

    Args:
        checkpointer: solo para ejecutar el subgrafo de forma aislada (tests).
                      Dentro del pipeline se deja en None y se usa el del padre,
                      que los `interrupt()` de los HITL necesitan.

    Returns:
        Grafo compilado listo para ser añadido como nodo al grafo principal.
    """
    graph = StateGraph(State)

    graph.add_node("GenerateSediciTargetConfig", generate_sedici_target_crosswalk_config)
    graph.add_node("MapToSediciFormat",          map_to_sedici_format)
    graph.add_node("MetadataCorrections",        metadata_corrections)
    graph.add_node("GenerateSafToImport",        generate_saf_to_import)
    graph.add_node("ValidateDspaceTarget",       validate_dspace_target)
    graph.add_node("DspaceTargetReview",         review_dspace_target)
    graph.add_node("DryRunImport",               dry_run_import)
    graph.add_node("ApproveImport",              approve_import)
    graph.add_node("ImportToDspace",             import_to_dspace)

    graph.add_edge(START,                        "GenerateSediciTargetConfig")
    graph.add_edge("GenerateSediciTargetConfig", "MapToSediciFormat")
    graph.add_edge("MapToSediciFormat",          "MetadataCorrections")
    graph.add_edge("MetadataCorrections",        "GenerateSafToImport")
    # Un SAF que no se pudo generar corta antes de tocar DSpace (H4)
    graph.add_conditional_edges(
        "GenerateSafToImport",
        make_error_router("GenerateSafToImport", "ValidateDspaceTarget"),
        error_destinations("GenerateSafToImport", "ValidateDspaceTarget"),
    )

    graph.add_conditional_edges(
        "ValidateDspaceTarget",
        route_dspace_check("DryRunImport"),
        ["DryRunImport", "DspaceTargetReview", END],
    )
    graph.add_conditional_edges(
        "DspaceTargetReview",
        route_unless_terminated("ValidateDspaceTarget"),
        ["ValidateDspaceTarget", END],
    )
    graph.add_conditional_edges(
        "DryRunImport",
        route_dspace_check("ApproveImport"),
        ["ApproveImport", "DspaceTargetReview", END],
    )
    graph.add_conditional_edges(
        "ApproveImport",
        route_unless_terminated("ImportToDspace"),
        ["ImportToDspace", END],
    )
    graph.add_edge("ImportToDspace",             END)

    return graph.compile(checkpointer=checkpointer, name="ExportSubgraph")
