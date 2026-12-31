"""
Definición del State compartido del grafo LangGraph.

Este módulo centraliza el TypedDict State para evitar importaciones
circulares entre los nodos del grafo y facilitar su reutilización.
"""

import os
from datetime import datetime
from typing import Annotated, Literal, Optional, TypedDict
try:
    from typing import NotRequired
except ImportError:
    from typing_extensions import NotRequired

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages

from pydantic import BaseModel, ConfigDict, Field

from packages.bulk_import.errors.contract import ErrorContract, merge_node_errors
from packages.bulk_import.errors.recovery import RecoveryEvent, merge_recovery_events


# Ruta por defecto para configuraciones de crosswalk
DEFAULT_CONFIGS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "scripts", "crosswalk", "configs")
)


class PipelineTermination(TypedDict):
    """
    Finalización de una fase que detiene el pipeline.

    La escriben los nodos que detectan la condición (o FinalizePipeline,
    si una fase terminó con errores sin resolver) y la leen los gates
    entre fases.
    """

    kind: Literal["fatal", "human_abort", "empty_batch"]
    code: str      # Código estable: el del error que la causó (ej. "DRY_RUN_FAILED") o el de la decisión (ej. "EMPTY_BATCH")
    phase: str     # Fase que terminó: "Ingest", "CrosswalkDedup" o "Export"
    node: str      # Nodo que originó la finalización
    message: str   # Texto legible para el operador
    cause: NotRequired[ErrorContract]  # Error que causó una finalización "fatal" (D4)


class BatchSummary(BaseModel):
    """
    Recorrido del lote desde la fuente hasta el paquete SAF (evidencia de ApproveImport).

    Cada contador es None cuando esa etapa no corrió en el lote (por ejemplo, la
    cuarentena de PDFs en un lote que entró como CSV).
    """

    model_config = ConfigDict(frozen=True)

    source_rows: Optional[int] = None           # filas del CSV de origen (o PDFs extraídos)
    pdf_quarantined: Optional[int] = None       # PDFs que no se pudieron extraer
    pending_review: int = 0                     # filas en pending_to_review.csv (curación y saneamiento)
    sent_to_dedup: Optional[int] = None         # filas enviadas al Deduplicador
    reconciled: Optional[int] = None            # filas que quedaron después de la deduplicación
    duplicates_discarded: Optional[int] = None  # sent_to_dedup - reconciled
    enrichment: dict[str, int] = Field(default_factory=dict)  # enrichment_stats, si el enriquecimiento corrió
    suggestions: dict[str, int] = Field(default_factory=dict)  # suggestion_stats, si el enriquecimiento corrió


class ImportApproval(BaseModel):
    """
    Evidencia del dry-run que ve el operador en ApproveImport (D26 de H4).

    La escribe DryRunImport cuando el dry-run termina bien; ApproveImport la lee
    del estado, así que lo que se aprueba es lo que se mostró (H3).
    """

    model_config = ConfigDict(frozen=True)

    collection: str              # UUID de la colección destino
    process_id: Optional[str]    # proceso de DSpace del dry-run
    item_count: int              # ítems del paquete SAF
    saf_path: str                # paquete SAF que se va a importar
    log_summary: str = ""        # resumen del log del dry-run (saneado y truncado)
    omitted_columns: list[str] = Field(default_factory=list)  # columnas de la fuente que no se mapearon a SEDICI
    batch_summary: BatchSummary = Field(default_factory=BatchSummary)  # contadores del lote, de la fuente al SAF


class State(TypedDict):
    """
    Estado compartido del pipeline de importación a SEDICI.

    Cada campo representa un artefacto producido o consumido por un
    nodo del grafo. Los campos obligatorios se definen directamente
    y los opcionales se marcan como NotRequired.
    """

    messages: Annotated[list[BaseMessage], add_messages]

    # --- Paso 1: Inputs Obligatorios (Required) ---
    repository_csv_path: str          # CSV exportado de SEDICI (ej. export_10915_all.csv)
    source_csv_path: str              # CSV de ítems a importar (ej. result-14531-Romero.csv)
    source_name: str                  # Nombre del repositorio origen, ej. "unlp_doaj"
    dspace_collection: str            # UUID de la colección destino en SEDICI (ej. "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f")
    input_source_type: Literal["csv", "pdf_minio"]  # Tipo de fuente: CSV directo o PDFs en MinIO

    # --- MinIO ---
    minio_bucket: NotRequired[str]    # Bucket de MinIO donde están los PDFs
    minio_prefix: NotRequired[str]    # Prefijo (carpeta) dentro del bucket

    # --- Enriquecimiento de Metadatos ---
    enrichment_enabled: NotRequired[bool]         # Habilita el enriquecimiento con AIRA, antes de la deduplicación
    enrichment_stats: NotRequired[dict]           # Filas por resultado: {total, enriched, partial, not_found, isbn_mismatch, skipped, errors}, o {total, omitted}
    enrichment_results_path: NotRequired[Optional[str]]  # JSONL con lo que se encontró y se completó en cada fila; None si se siguió sin AIRA
    suggestion_stats: NotRequired[dict]           # Filas buscadas por título para el revisor: {searched, matched, ambiguous, not_found, errors}, o {omitted}
    enrichment_suggestions_path: NotRequired[Optional[str]]  # JSONL con las obras parecidas; None si se siguió sin sugerencias

    # --- Control del Pipeline ---
    pipeline_status: NotRequired[Literal["running", "paused_for_review", "failed", "completed"]]
    # Errores abiertos por nodo (D6). Un nodo devuelve {"node_errors": {nodo: ErrorContract}} para
    # registrar su error y {"node_errors": {nodo: None}} para borrarlo: el reducer combina por clave.
    node_errors: NotRequired[Annotated[dict[str, ErrorContract], merge_node_errors]]
    recovery_attempts: NotRequired[dict[str, int]]  # Intentos del agente de N1 por nodo (D10)
    termination: NotRequired[PipelineTermination] # Finalización que detiene el pipeline en el borde de una fase
    # Pasos de la recuperación de cada error (D-E): de acá salen las métricas de la §4.11 (packages/bulk_import/errors/metrics.py)
    recovery_events: NotRequired[Annotated[list[RecoveryEvent], merge_recovery_events]]

    # --- Directorio de Ejecución (Workspace) ---
    workspace_dir: NotRequired[str]   # Ruta de la carpeta del lote: runs/{source_name}_{fecha}_{cant}
    
    # --- Paso 1b: Curación de Metadatos PDF ---
    curated_csv_path: NotRequired[str]              # CSV con ítems aptos (limpios + curados exitosamente); continúa el pipeline
    pdf_quarantine_path: NotRequired[Optional[str]] # CSV con los PDFs que no se pudieron extraer (D16)
    pending_to_review_csv_path: NotRequired[str]    # CSV de cuarentena con ítems que requieren revisión manual (curation_needed=True o sin_datos)
    curation_stats: NotRequired[dict]               # Estadísticas del proceso de curación: {total, limpias, curadas, marcadas, errores}
    synthetic_id_column: NotRequired[Optional[str]] # Nombre de la columna sintética inyectada en ingesta si no había ID válido
    
    # --- Paso 2: Crosswalk configs y outputs intermedios (Opcionales / Derivados) ---
    source_crosswalk_config: NotRequired[str]        # JSON de crosswalk para el repositorio origen → formato genérico (puede ser generado por agente)
    source_crosswalk_draft: NotRequired[Optional[dict]]  # Borrador del crosswalk origen pendiente de SeparatorRegexReview / FinalizeSourceCrosswalkConfig
    sedici_crosswalk_config: NotRequired[str]        # JSON de crosswalk para SEDICI → formato genérico
    sedici_target_crosswalk_config: NotRequired[str] # JSON de crosswalk origen → formato SEDICI
    sedici_omitted_columns: NotRequired[list[str]]   # Columnas reconciliadas que no se mapearon a SEDICI (las muestra ApproveImport)

    generic_source_csv_path: NotRequired[str]       # CSV del repositorio origen en formato genérico
    generic_sedici_csv_path: NotRequired[str]       # CSV de SEDICI en formato genérico

    # --- Paso 3a: PreDedupSanitizer ---
    sanitized_source_csv_path: NotRequired[str]     # Copia de la fuente sin cuarentena y con la clave de fila: la reconcilia MetadataReconciliation
    dedup_row_id_column: NotRequired[Optional[str]] # Columna de clave de fila de la fuente saneada (se borra antes de exportar)
    dedup_source_csv_path: NotRequired[str]         # Copia de la fuente que se envía al Deduplicador (csv_file2); nunca se importa
    dedup_sedici_csv_path: NotRequired[str]         # Copia de SEDICI que se envía al Deduplicador (csv_file1), con placeholders

    # --- Paso 3: Deduplicación ---
    dedup_output_csv_path: NotRequired[str]         # CSV de resultado del deduplicador
    applied_corrections: NotRequired[list[dict]]    # Registro de correcciones y normalizaciones aplicadas

    # --- Paso 4: Reconciliación de metadatos ---
    reconciled_csv_path: NotRequired[str]           # CSV con ítems a importar reconciliados

    # --- Paso 5: Mapeo a formato SEDICI ---
    sedici_ready_csv_path: NotRequired[str]          # CSV final listo para importar a SEDICI

    # --- Umbrales de aceptación para deduplicación ---
    umbral_seguro: NotRequired[int]                 # Porcentaje por debajo del cual se considera seguro (default: 10)
    umbral_revision: NotRequired[int]               # Porcentaje por encima del cual se descarta (default: 30)

    # --- Paso 8: SAF output ---
    saf_output_path: NotRequired[str]               # Directorio donde se generará el SAF (Simple Archive Format)

    # --- Paso 9: Importación a DSpace ---
    import_mapfile_path: NotRequired[str]           # Path local donde se guardará el mapfile generado por DSpace
    import_exclude_bitstreams: NotRequired[bool]    # Si es True (default), excluye bitstreams del proceso de importación
    import_approval: NotRequired[Optional[ImportApproval]]  # Evidencia del dry-run para ApproveImport
    