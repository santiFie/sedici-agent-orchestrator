"""
Subgrafo de Ingesta.

Normaliza las distintas fuentes de entrada a un CSV de metadatos
unificado para que el resto del pipeline pueda consumirlo de forma
transparente.

Flujos:
  - "csv":       state["source_csv_path"] ya existe → valida estructura/integridad con ValidateInputCSVs → END.
  - "pdf_minio": descarga PDFs desde MinIO, extrae metadatos, cura el CSV y valida con ValidateInputCSVs.

Topología:
  START
    ├─ (csv)       → ValidateInputCSVs → END
    └─ (pdf_minio) → PDFIngest → CurateMetadata → ValidateInputCSVs → END

  MinIO caído o con timeout: PDFIngest → ErrorReview[PDFIngest] ─reintentar más tarde→ PDFIngest · abort→ END
  Sin PDFs (PDF_NONE_FOUND): ErrorReview[PDFIngest] ─otra ubicación→ PDFIngest · lote vacío→ END (empty_batch) · abort→ END
  Un error fatal de PDFIngest o de CurateMetadata va a END (router de escalamiento, H4).

La curación solo se aplica cuando los metadatos fueron generados
automáticamente desde PDFs, ya que los CSV provistos por el usuario
se asumen correctos.
"""

from langgraph.graph import END, START, StateGraph

from packages.bulk_import.errors.wiring import add_error_edges, add_error_review, add_node
from packages.bulk_import.state import State
from packages.bulk_import.nodes.ingest_nodes import CHANGE_LOCATION, CONFIRM_EMPTY, pdf_ingest_node, route_input_source
from packages.bulk_import.nodes.curation_nodes import curate_metadata_node
from packages.bulk_import.nodes.validation_node import validate_input_csvs_node


async def build_ingest_subgraph():
    """
    Construye y compila el subgrafo de ingesta con validación temprana de CSVs.

    Returns:
        Grafo compilado listo para ser añadido como nodo al grafo principal.
    """
    graph = StateGraph(State)

    add_node(graph, "PDFIngest", pdf_ingest_node)
    add_node(graph, "CurateMetadata", curate_metadata_node)
    add_node(graph, "ValidateInputCSVs", validate_input_csvs_node)

    # El enrutamiento se hace directamente desde START con conditional_edges.
    graph.add_conditional_edges(
        START,
        route_input_source,
        {
            "csv":       "ValidateInputCSVs",
            "pdf_minio": "PDFIngest",
        },
    )
    # Sin PDFs (D3): cambiar la ubicación, confirmar el lote vacío o abortar
    add_error_review(graph, "PDFIngest", options=[CHANGE_LOCATION, CONFIRM_EMPTY])
    # Un error fatal de PDFIngest o CurateMetadata corta el subgrafo: el gate de la fase lo lee
    add_error_edges(graph, "PDFIngest", "CurateMetadata")
    add_error_edges(graph, "CurateMetadata", "ValidateInputCSVs")
    graph.add_edge("ValidateInputCSVs", END)

    return graph.compile(name="IngestSubgraph")
