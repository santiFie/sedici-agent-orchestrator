"""
Catálogo central de codes de error (D3, D29).

Cada code declara:
  - `category`: su nivel de entrada en el escalamiento. `build_error` la deduce
    del code, así que un nodo nunca elige la categoría a mano.
  - `description`: qué significa, para el operador y la documentación.
  - `context_model`: el modelo del `context` (D25).
  - `review`: cómo se revisa en un `ErrorReview`, si se revisa (D14). Las
    opciones indican su intención (D21).

Solo entran **errores**. Las finalizaciones que son decisiones (`human_abort`
como `OPERATOR_ABORTED` o `IMPORT_REJECTED`, y `empty_batch` con `EMPTY_BATCH`) siguen siendo
codes de `PipelineTermination` (D4).
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

from packages.bulk_import.errors.context import (
    CrosswalkConfigContext,
    CrosswalkJobContext,
    DedupContext,
    DspaceProcessContext,
    DspaceTargetContext,
    EnrichmentContext,
    ErrorContext,
    InputCsvContext,
    MinioContext,
    PathContext,
    PdfBatchContext,
    SafContext,
    SanitizerPreflightContext,
    SanitizerSchemaContext,
    SediciTitleContext,
)
from packages.bulk_import.errors.contract import ErrorCategory
from packages.bulk_import.errors.intent import CONTINUE, RETRY, TERMINATE, Intent, resume_at


class ReviewSpec(BaseModel):
    """Cómo se presenta un code en un `ErrorReview`: texto fijo, severidad y opciones."""

    model_config = ConfigDict(frozen=True)

    title: str
    severity: Literal["info", "warning", "error"] = "error"
    options: Mapping[str, Intent] = Field(min_length=1)  # id de opción → intención
    presenter: str = "key_value"  # familia de presentador (F4)


class ErrorCodeSpec(BaseModel):
    """Entrada del catálogo."""

    model_config = ConfigDict(frozen=True)

    category: ErrorCategory
    description: str
    context_model: type[ErrorContext] = ErrorContext
    review: Optional[ReviewSpec] = None


# Revisión de un error transitorio que agotó sus reintentos (D30)
_RETRY_LATER_REVIEW = ReviewSpec(
    title="El servicio no responde",
    severity="warning",
    options={"retry_later": RETRY, "abort": TERMINATE},
)

# Revisión de un job que el servidor no pudo completar: el servicio responde, pero falló (H6, D8)
_JOB_FAILED_REVIEW = ReviewSpec(
    title="El servicio falló al procesar el pedido",
    severity="warning",
    options={"retry_later": RETRY, "abort": TERMINATE},
)

# Revisión de AIRA cuando reintentar no sirve: el lote se puede importar sin enriquecer (spec 019, D5)
_CONTINUE_WITHOUT_AIRA_REVIEW = ReviewSpec(
    title="No se pudo usar el servicio de enriquecimiento",
    severity="warning",
    options={"continue_without_aira": CONTINUE, "abort": TERMINATE},
)

# El destino de la importación se revalida siempre desde ValidateDspaceTarget (D21)
_DSPACE_TARGET = resume_at("dspace_target")


_CODES: dict[str, ErrorCodeSpec] = {
    # ------------------------------------------------------------------
    # Nodos con LLM (todas las fases; H6, D15)
    # ------------------------------------------------------------------
    "LLM_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "Ningún proveedor de LLM respondió: fallaron todos los del fallback o no hay API keys configuradas "
            "(GROQ_API_KEY, NVIDIA_API_KEY, OPEN_ROUTER_API_KEY)."
        ),
    ),
    "LLM_OUTPUT_INVALID": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El LLM respondió, pero su salida no respeta el formato pedido y no se puede interpretar.",
    ),
    # ------------------------------------------------------------------
    # Artefactos internos (todas las fases)
    # ------------------------------------------------------------------
    "CONFIG_UNREADABLE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "Un config interno (crosswalk o catálogo de regex) falta, no es JSON válido o no tiene la estructura "
            "esperada. Los configs se validan antes de guardarse, así que indica una invariante rota."
        ),
        context_model=PathContext,
    ),
    "CSV_UNREADABLE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "Un CSV intermedio del workspace falta o no se puede leer. Los CSV se validan al entrar, así que "
            "indica una invariante rota."
        ),
        context_model=PathContext,
    ),
    # ------------------------------------------------------------------
    # Ingest
    # ------------------------------------------------------------------
    "MINIO_BUCKET_NOT_FOUND": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El bucket de MinIO indicado no existe.",
        context_model=MinioContext,
    ),
    "MINIO_AUTH_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="MinIO rechazó las credenciales o los permisos (MINIO_ROOT_USER y MINIO_ROOT_PASSWORD en .env).",
        context_model=MinioContext,
    ),
    "MINIO_SERVICE_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="MinIO no responde (50X o sin conexión).",
        context_model=MinioContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "MINIO_TIMEOUT": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="MinIO no respondió dentro del tiempo máximo de espera.",
        context_model=MinioContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "PDF_EXTRACTOR_AUTH_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El extractor de metadatos rechazó la API key o los permisos (METADATA_EXTRACTOR_API_KEY en .env).",
        context_model=MinioContext,
    ),
    "PDF_NONE_FOUND": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="No hay PDFs en el bucket y prefijo indicados: puede ser un prefijo equivocado (D3).",
        context_model=MinioContext,
        review=ReviewSpec(
            title="No se encontraron PDFs",
            severity="warning",
            options={"change_location": RETRY, "confirm_empty": TERMINATE, "abort": TERMINATE},
        ),
    ),
    "PDF_ALL_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No se pudo extraer ningún PDF del lote; todos quedaron en cuarentena.",
        context_model=PdfBatchContext,
    ),
    "SOURCE_CSV_MISSING": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No existe el CSV de origen que hay que curar.",
        context_model=PathContext,
    ),
    "INPUT_CSV_MISSING": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No existe uno de los CSV de entrada.",
        context_model=InputCsvContext,
    ),
    "INPUT_CSV_EMPTY": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="Uno de los CSV de entrada está vacío.",
        context_model=InputCsvContext,
    ),
    "INPUT_CSV_UNREADABLE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="Uno de los CSV de entrada no se puede leer.",
        context_model=InputCsvContext,
    ),
    "INPUT_CSV_MISSING_COLUMNS": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="A uno de los CSV de entrada le faltan columnas obligatorias.",
        context_model=InputCsvContext,
    ),
    # ------------------------------------------------------------------
    # CrosswalkDedup
    # ------------------------------------------------------------------
    "CROSSWALK_CONFIG_INVALID": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="El config de crosswalk generado sigue siendo inválido después del reintento con feedback.",
        context_model=CrosswalkConfigContext,
        review=ReviewSpec(
            title="No se pudo generar un config de crosswalk válido",
            options={"retry": resume_at("source_config"), "abort": TERMINATE},
        ),
    ),
    "CROSSWALK_SERVICE_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="El servicio de crosswalk no responde.",
        context_model=CrosswalkJobContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "CROSSWALK_JOB_TIMEOUT": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="El crosswalk no terminó dentro del tiempo máximo del nodo.",
        context_model=CrosswalkJobContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "CROSSWALK_AUTH_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El servicio de crosswalk rechazó las credenciales o no están configuradas (CROSSWALK_API_* en .env).",
        context_model=CrosswalkJobContext,
    ),
    "CROSSWALK_REQUEST_INVALID": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El servicio de crosswalk rechazó el pedido (400): el CSV, el config o los parámetros no son válidos.",
        context_model=CrosswalkJobContext,
    ),
    "CROSSWALK_PROTOCOL_ERROR": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "La API de crosswalk no es la que espera el cliente: la ruta no existe (404/405) "
            "o la respuesta no trae el id del job o el token."
        ),
        context_model=CrosswalkJobContext,
    ),
    "CROSSWALK_JOB_FAILED": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description=(
            "El servidor de crosswalk falló (500), el job terminó FAILED o CANCELLED, "
            "o sus resultados no están disponibles."
        ),
        context_model=CrosswalkJobContext,
        review=_JOB_FAILED_REVIEW,
    ),
    "SANITIZER_INPUT_UNREADABLE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El sanitizer no pudo leer el CSV genérico o el CSV fuente.",
        context_model=PathContext,
    ),
    "SANITIZER_SCHEMA_INCOMPLETE": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "Al CSV genérico le faltan columnas que exige el Deduplicador (title, author, date) o una "
            "columna obligatoria no tiene ningún dato utilizable en todo el lote: hay que revisar el config de crosswalk."
        ),
        context_model=SanitizerSchemaContext,
    ),
    "SANITIZER_PREFLIGHT_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="Después de sanitizar, las copias para el Deduplicador todavía tienen filas que el backend rechazaría.",
        context_model=SanitizerPreflightContext,
    ),
    "DEDUP_SERVICE_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="El servicio de deduplicación no responde.",
        context_model=DedupContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "DEDUP_JOB_TIMEOUT": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="El job de deduplicación no terminó dentro del tiempo de espera.",
        context_model=DedupContext,
        review=_RETRY_LATER_REVIEW,
    ),
    "DEDUP_DATA_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description=(
            "El deduplicador rechazó uno de los CSV con un 400 que el PreDedupSanitizer no previó "
            "(desfase entre la réplica de sus reglas y el backend)."
        ),
        context_model=DedupContext,
        review=ReviewSpec(
            title="El deduplicador rechazó un CSV",
            options={"provide_manual_csv": RETRY, "abort": TERMINATE},
            presenter="dedup_rejection",
        ),
    ),
    "DEDUP_REQUEST_INVALID": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El deduplicador rechazó los parámetros del pedido (no los CSV): es un error del cliente.",
        context_model=DedupContext,
    ),
    "DEDUP_AUTH_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El deduplicador rechazó las credenciales o no están configuradas (CROSSWALK_API_* en .env).",
        context_model=DedupContext,
    ),
    "DEDUP_JOB_FAILED": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description=(
            "El servidor del deduplicador falló (500), el job terminó FAILED o CANCELLED, "
            "o sus resultados no están disponibles."
        ),
        context_model=DedupContext,
        review=_JOB_FAILED_REVIEW,
    ),
    "DEDUP_PROTOCOL_ERROR": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "La API del deduplicador no es la que espera el cliente: la ruta no existe (404/405) "
            "o la respuesta no trae el id del job o el token."
        ),
        context_model=DedupContext,
    ),
    "DEDUP_OUTPUT_WRITE_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No se pudo escribir el resultado de la deduplicación.",
        context_model=DedupContext,
    ),
    "GENERIC_CSV_MISSING": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No existe el CSV genérico que hay que enriquecer.",
        context_model=PathContext,
    ),
    "ENRICHMENT_SERVICE_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="AIRA, el servicio de enriquecimiento, no responde o no terminó a tiempo.",
        context_model=EnrichmentContext,
        review=ReviewSpec(
            title="El servicio de enriquecimiento no responde",
            severity="warning",
            options={"retry_later": RETRY, "continue_without_aira": CONTINUE, "abort": TERMINATE},
        ),
    ),
    "ENRICHMENT_SERVICE_FAILED": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="AIRA respondió con un error interno (500).",
        context_model=EnrichmentContext,
        review=ReviewSpec(
            title="El servicio de enriquecimiento falló",
            severity="warning",
            options={"retry_later": RETRY, "continue_without_aira": CONTINUE, "abort": TERMINATE},
        ),
    ),
    "ENRICHMENT_CONTRACT_ERROR": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description=(
            "AIRA rechazó la solicitud (422) o respondió algo inesperado: AIRA_API_URL apunta a otro servicio, o "
            "la versión de AIRA no es compatible."
        ),
        context_model=EnrichmentContext,
        review=_CONTINUE_WITHOUT_AIRA_REVIEW,
    ),
    "ENRICHMENT_NOT_CONFIGURED": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="El enriquecimiento está habilitado, pero falta la URL de AIRA (AIRA_API_URL en .env).",
        context_model=EnrichmentContext,
        review=_CONTINUE_WITHOUT_AIRA_REVIEW,
    ),
    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    "SEDICI_TITLE_MISSING": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description=(
            "Con el enriquecimiento habilitado, hay filas que llegaron al CSV de SEDICI sin título. El sanitizer ya "
            "apartó las que no lo tenían, así que se perdió después: hay que revisar el config hacia SEDICI."
        ),
        context_model=SediciTitleContext,
    ),
    "SAF_GENERATION_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No se pudo generar el paquete SAF.",
        context_model=SafContext,
    ),
    "DSPACE_AUTH_REJECTED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="DSpace rechazó las credenciales o los permisos (credenciales DSPACE_* en .env).",
        context_model=DspaceTargetContext,
    ),
    "DSPACE_COLLECTION_NOT_FOUND": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="La colección destino no existe en DSpace.",
        context_model=DspaceTargetContext,
        review=ReviewSpec(
            title="La colección destino no existe",
            options={"change_collection": _DSPACE_TARGET, "abort": TERMINATE},
        ),
    ),
    "DSPACE_COLLECTION_INVALID": ErrorCodeSpec(
        category=ErrorCategory.HUMAN_RECOVERABLE,
        description="El identificador de la colección destino no es un UUID válido.",
        context_model=DspaceTargetContext,
        review=ReviewSpec(
            title="La colección destino no es válida",
            options={"change_collection": _DSPACE_TARGET, "abort": TERMINATE},
        ),
    ),
    "DSPACE_UNAVAILABLE": ErrorCodeSpec(
        category=ErrorCategory.TRANSIENT,
        description="DSpace no responde (50X, sin conexión o timeout).",
        context_model=DspaceTargetContext,
        review=ReviewSpec(
            title="DSpace no responde",
            severity="warning",
            options={"retry_later": _DSPACE_TARGET, "abort": TERMINATE},
        ),
    ),
    "DRY_RUN_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="El dry-run de la importación terminó con errores.",
        context_model=DspaceProcessContext,
    ),
    "IMPORT_FAILED": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="La importación definitiva falló sin efectos confirmados en DSpace.",
        context_model=DspaceProcessContext,
    ),
    "IMPORT_OUTCOME_UNKNOWN": ErrorCodeSpec(
        category=ErrorCategory.FATAL,
        description="No se sabe si la importación definitiva tuvo efectos en DSpace.",
        context_model=DspaceProcessContext,
    ),
}

# Vista de solo lectura: el catálogo no se modifica en tiempo de ejecución
ERROR_CODES: Mapping[str, ErrorCodeSpec] = MappingProxyType(_CODES)


def get_spec(code: str) -> ErrorCodeSpec:
    """
    Devuelve la entrada del catálogo de un code.

    Raises:
        ValueError: si el code no está en el catálogo (D3).
    """
    try:
        return ERROR_CODES[code]
    except KeyError:
        raise ValueError(f"Code de error desconocido: '{code}'. Agregalo a packages/bulk_import/errors/catalog.py.") from None
