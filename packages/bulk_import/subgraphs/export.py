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
                        ├─ colección / caído ─→ ErrorReview[ValidateDspaceTarget] ─┬─ reintentar / colección → ValidateDspaceTarget
                        └─ termination ───────→ END                                └─ abort ─────────────────→ END
  DryRunImport ─┬─ ok ─────→ ApproveImport ─┬─ aprueba → ImportToDspace → END
                ├─ caído ──→ ErrorReview[DryRunImport] (vuelve a ValidateDspaceTarget)
                └─ termination → END        └─ rechaza → END
  MapToSediciFormat ── crosswalk caído o con falla ─→ ErrorReview[MapToSediciFormat] (reintenta el nodo o aborta)

Los routers de errores salen del registro de perfiles (`make_error_router`) y las
revisiones (`ErrorReview`, `ApproveImport`) eligen su destino con `Command(goto)`
según la intención de la opción (D21), así que no tienen aristas de salida.
"""

from langgraph.graph import END, START, StateGraph

from packages.bulk_import.errors.wiring import add_error_edges, add_error_review, add_node
from packages.bulk_import.state import State
from packages.bulk_import.nodes.target_crosswalk_agent import generate_sedici_target_crosswalk_config
from packages.bulk_import.nodes.dspace_target_node import CHANGE_COLLECTION, validate_dspace_target
from packages.bulk_import.nodes.import_node import approve_import, dry_run_import
from packages.bulk_import.nodes.pipeline_nodes import (
    generate_saf_to_import,
    import_to_dspace,
    map_to_sedici_format,
    metadata_corrections,
)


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

    add_node(graph, "GenerateSediciTargetConfig", generate_sedici_target_crosswalk_config)
    add_node(graph, "MapToSediciFormat",          map_to_sedici_format)
    add_node(graph, "MetadataCorrections",        metadata_corrections)
    add_node(graph, "GenerateSafToImport",        generate_saf_to_import)
    add_node(graph, "ValidateDspaceTarget",       validate_dspace_target)
    add_node(graph, "DryRunImport",               dry_run_import)
    add_node(graph, "ApproveImport",              approve_import, destinations=approve_import.destinations())
    add_node(graph, "ImportToDspace",             import_to_dspace)  # pivot: nunca se reintenta solo
    add_error_review(graph, "MapToSediciFormat")
    add_error_review(graph, "ValidateDspaceTarget", options=[CHANGE_COLLECTION])
    add_error_review(graph, "DryRunImport")

    graph.add_edge(START,                        "GenerateSediciTargetConfig")
    add_error_edges(graph, "GenerateSediciTargetConfig", "MapToSediciFormat")
    add_error_edges(graph, "MapToSediciFormat",    "MetadataCorrections")
    add_error_edges(graph, "MetadataCorrections",  "GenerateSafToImport")
    # Un SAF que no se pudo generar corta antes de tocar DSpace (H4)
    add_error_edges(graph, "GenerateSafToImport",  "ValidateDspaceTarget")
    add_error_edges(graph, "ValidateDspaceTarget", "DryRunImport")
    add_error_edges(graph, "DryRunImport",         "ApproveImport")
    graph.add_edge("ImportToDspace",             END)

    return graph.compile(checkpointer=checkpointer, name="ExportSubgraph")
