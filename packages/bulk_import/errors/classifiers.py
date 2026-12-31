"""
Clasificadores por dominio: excepción → code del catálogo (camino 2 de D9).

Un clasificador recibe la excepción que agotó la `RetryPolicy` y el estado con
el que corrió el nodo, y devuelve una `Classification` o `None`. `None` significa
"no la reconozco": el `error_handler` la relanza y la ejecución falla (D7).

Cada dominio tiene su clasificador y sus codes, con los mismos criterios (H6):
credenciales y contrato roto son fatales; servicio caído, timeout y falla del
servidor se pueden reintentar más tarde. Los clasificadores no arman el
`ErrorContract` (eso lo hace el `error_handler` con `build_error`), así no
dependen del catálogo ni del estado.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

import httpx
import urllib3.exceptions
from langchain_core.exceptions import OutputParserException
from langgraph.errors import NodeTimeoutError
from minio.error import S3Error, ServerError

from packages.bulk_import.clients.dspace_import_client import classify_dspace_error
from packages.bulk_import.clients.metadata_extractor_client import MetadataExtractorError
from packages.bulk_import.errors.artifacts import ArtifactReadError
from packages.bulk_import.errors.service_codes import service_code
from packages.bulk_import.errors.transient import MINIO_NETWORK_ERRORS, is_transient
from packages.bulk_import.utils.llm_errors import LLM_ERRORS
from packages.clients.errors import DataRejected, ServiceError


@dataclass(frozen=True)
class Classification:
    """Code, mensaje y `context` de una excepción reconocida."""

    code: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)


Classifier = Callable[[BaseException, Mapping[str, Any]], Optional[Classification]]


def _service_attrs(exc: BaseException) -> dict[str, Any]:
    """Atributos estructurados de una excepción de cliente REST (D25), solo los que tienen valor."""
    attrs = {
        "http_status": getattr(exc, "http_status", None),
        "job_id": getattr(exc, "job_id", None),
        "detail": getattr(exc, "detail", None) or str(exc),
    }
    return {key: value for key, value in attrs.items() if value is not None}


def classify_service_error(
    exc: BaseException, services: tuple[str, ...], context: Mapping[str, Any],
) -> Optional[Classification]:
    """
    Excepción de `packages.clients` de uno de los `services` del nodo → su code (spec 017, D5).

    El code sale de la tabla del servicio (`service_codes.py`); el mensaje es el de la excepción y
    el `context`, el que arma el clasificador del nodo. Devuelve None si la excepción no es de la
    jerarquía, es de otro servicio o no tiene code.

    El clasificador del nodo MUST devolver directamente este resultado ante un `ServiceError`, sin
    seguir con sus reglas de librería: una excepción de otro servicio podría caer en una de ellas
    (por ejemplo, `is_transient` reconoce cualquier `ServiceUnavailable`) en lugar de dar None y
    dejar que `first_match` pruebe el siguiente clasificador.
    """
    code = service_code(exc, services)
    if code is None:
        return None
    return Classification(code, str(exc), dict(context))


def _rejection_attrs(exc: BaseException) -> dict[str, Any]:
    """Archivo, fila, campo y mensaje del backend de un `DataRejected`, solo los que tienen valor."""
    if not isinstance(exc, DataRejected):
        return {}
    attrs = {"file": exc.file, "row": exc.row, "field": exc.field, "backend_message": exc.backend_message}
    return {key: value for key, value in attrs.items() if value is not None}


def classify_deduplicate(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    `Deduplicate`. El cliente ya tradujo el protocolo a `packages.clients.errors` (spec 018):
      - vence el `TimeoutPolicy` del nodo → `DEDUP_JOB_TIMEOUT`;
      - excepción del deduplicador → su code en la tabla de `service_codes.py`. Un `DataRejected`
        (`400` que señala un CSV) suma al `context` el archivo, la fila y el campo, para la revisión;
      - cualquier otra excepción no se reconoce: la ejecución falla (D7).
    """
    context = {"output_path": state.get("dedup_output_csv_path"), **_service_attrs(exc)}
    if isinstance(exc, NodeTimeoutError):
        return Classification("DEDUP_JOB_TIMEOUT", f"La deduplicación superó el tiempo máximo de espera: {exc}", context)
    if isinstance(exc, ServiceError):
        return classify_service_error(exc, ("deduplicator",), {**context, **_rejection_attrs(exc)})
    return None


def classify_enrichment(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    Nodos que consultan AIRA (spec 019, D5):
      - vence el `TimeoutPolicy` del nodo → `ENRICHMENT_SERVICE_UNAVAILABLE`;
      - excepción de AIRA → su code en la tabla de `service_codes.py`;
      - cualquier otra excepción no se reconoce: la ejecución falla (D7).
    """
    attrs = _service_attrs(exc)
    attrs.pop("job_id", None)  # AIRA no tiene jobs
    context = {"path": state.get("generic_source_csv_path") or "", **attrs}
    if isinstance(exc, NodeTimeoutError):
        return Classification("ENRICHMENT_SERVICE_UNAVAILABLE", f"AIRA superó el tiempo máximo de espera: {exc}", context)
    if isinstance(exc, ServiceError):
        return classify_service_error(exc, ("aira",), context)
    return None


def crosswalk_classifier(input_key: str, config_key: str) -> Classifier:
    """
    Clasificador de un nodo de crosswalk que lee `state[input_key]` con el config `state[config_key]`.

    El cliente ya tradujo el protocolo a `packages.clients.errors` (spec 018):
      - vence el `TimeoutPolicy` del nodo → `CROSSWALK_JOB_TIMEOUT`;
      - excepción del servicio de crosswalk → su code en la tabla de `service_codes.py`;
      - cualquier otra excepción no se reconoce: la ejecución falla (D7).
    """
    def classify(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
        context = {
            "input_path": state.get(input_key) or "",
            "config_path": state.get(config_key) or "",
            **_service_attrs(exc),
        }
        if isinstance(exc, NodeTimeoutError):
            return Classification("CROSSWALK_JOB_TIMEOUT", f"El crosswalk superó el tiempo máximo de espera: {exc}", context)
        if isinstance(exc, ServiceError):
            return classify_service_error(exc, ("crosswalk",), context)
        return None

    return classify


# `InvalidBucketName`: MinIO rechaza el nombre aunque el SDK lo acepte (p. ej. "JAIO"), así que no puede existir
_MINIO_NO_BUCKET_CODES = frozenset({"NoSuchBucket", "InvalidBucketName"})
# Codes de S3 que indican un problema de credenciales o permisos (D13)
_MINIO_AUTH_CODES: frozenset[str] = frozenset({
    "AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken",
})
# Codes de S3 que equivalen a un servicio caído (50X)
_MINIO_DOWN_CODES: frozenset[str] = frozenset({"InternalError", "ServiceUnavailable", "SlowDown"})


def _is_minio_timeout(exc: BaseException) -> bool:
    """Timeout de conexión o de lectura, también si llega como causa de un `MaxRetryError`."""
    if isinstance(exc, urllib3.exceptions.MaxRetryError) and exc.reason is not None:
        exc = exc.reason
    # En urllib3 2.x `NewConnectionError` (conexión rechazada, DNS) hereda de `ConnectTimeoutError`
    return (
        isinstance(exc, urllib3.exceptions.TimeoutError)
        and not isinstance(exc, urllib3.exceptions.NewConnectionError)
    )


def classify_pdf_ingest(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    `PDFIngest`, cuando falla el acceso al bucket de MinIO (D13) o las credenciales del extractor:
      - excepción de `packages.clients` de MinIO o del extractor → su code en `service_codes.py`;
      - timeout de conexión o de lectura → `MINIO_TIMEOUT`;
      - error de red o `50X` → `MINIO_SERVICE_UNAVAILABLE`;
      - credenciales o permisos → `MINIO_AUTH_REJECTED` (fatal);
      - el bucket no existe, o MinIO no admite su nombre (p. ej. con mayúsculas) → `MINIO_BUCKET_NOT_FOUND` (fatal);
      - `401`/`403` del extractor de metadatos → `PDF_EXTRACTOR_AUTH_REJECTED` (fatal, D7 de H6).

    Las fallas de un PDF puntual no llegan acá: las clasifica `classify_pdf_item` y van a la
    cuarentena. Cualquier otro error no se reconoce: rompe la ejecución para que se corrija (nivel 3).
    """
    bucket = state.get("minio_bucket") or ""
    context = {"bucket": bucket, "prefix": state.get("minio_prefix") or "", "detail": str(exc)}
    if isinstance(exc, ServiceError):
        return classify_service_error(exc, ("minio", "metadata_extractor"), context)
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
        return Classification(
            "PDF_EXTRACTOR_AUTH_REJECTED",
            f"El extractor de metadatos rechazó las credenciales (METADATA_EXTRACTOR_API_KEY): {exc}",
            context,
        )
    if _is_minio_timeout(exc):
        return Classification("MINIO_TIMEOUT", f"MinIO no respondió a tiempo: {exc}", context)
    if isinstance(exc, MINIO_NETWORK_ERRORS):
        return Classification("MINIO_SERVICE_UNAVAILABLE", f"No se pudo conectar con MinIO: {exc}", context)
    if isinstance(exc, ServerError) and exc.status_code >= 500:
        return Classification("MINIO_SERVICE_UNAVAILABLE", f"MinIO no está disponible: {exc}", context)
    if isinstance(exc, S3Error):
        if exc.code in _MINIO_DOWN_CODES:
            return Classification("MINIO_SERVICE_UNAVAILABLE", f"MinIO no está disponible: {exc}", context)
        if exc.code in _MINIO_AUTH_CODES:
            return Classification("MINIO_AUTH_REJECTED", f"Problema de credenciales en MinIO: {exc}", context)
        if exc.code in _MINIO_NO_BUCKET_CODES:
            return Classification("MINIO_BUCKET_NOT_FOUND", f"El bucket '{bucket}' no existe en MinIO.", context)
    return None


@dataclass(frozen=True)
class ItemFailure:
    """
    Por qué un PDF puntual fue a la cuarentena de `PDFIngest`.

    No es un `ErrorContract`: el lote sigue, y el code es una etiqueta de la cuarentena
    (`pdf_quarantine.csv`), no una entrada del catálogo.
    """

    code: str
    message: str
    detail: str
    http_status: Optional[int] = None


def classify_pdf_item(exc: BaseException) -> Optional[ItemFailure]:
    """
    Falla de un PDF que no detiene el lote (H9). Se llama después de agotar los reintentos del PDF.
      - venció el timeout de lectura del extractor → `PDF_EXTRACTION_TIMEOUT` (D-A2: es ese PDF);
      - el extractor no pudo procesarlo (4xx, 500, sin `data`) → `PDF_EXTRACTION_FAILED`;
      - el objeto ya no está en MinIO (`NoSuchKey`) → `PDF_OBJECT_MISSING`;
      - un error transitorio que siguió después de los reintentos → `PDF_SERVICE_UNAVAILABLE`.

    Devuelve None para lo que no es una falla del ítem: credenciales (fatal) y errores no
    previstos (nivel 3) tienen que escapar del nodo.
    """
    detail = str(exc)
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout)):
        return ItemFailure("PDF_EXTRACTION_TIMEOUT", "El extractor no respondió a tiempo para este PDF.", detail)
    if isinstance(exc, MetadataExtractorError):
        return ItemFailure(
            "PDF_EXTRACTION_FAILED", f"El extractor no pudo procesar el PDF: {exc.message}", detail, exc.http_status,
        )
    if isinstance(exc, S3Error) and exc.code == "NoSuchKey":
        return ItemFailure("PDF_OBJECT_MISSING", "El PDF ya no está en MinIO.", detail)
    if is_transient(exc):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        return ItemFailure(
            "PDF_SERVICE_UNAVAILABLE", "MinIO o el extractor no respondieron después de los reintentos.", detail, status,
        )
    return None


def classify_llm(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    Falla del LLM de un nodo `NodeKind.LLM`: siempre es fatal (D15).
      - fallaron todos los proveedores del fallback, o no hay ninguno configurado → `LLM_UNAVAILABLE`;
      - el modelo respondió algo que no se puede interpretar → `LLM_OUTPUT_INVALID`.
    """
    context = {"detail": str(exc)}
    if isinstance(exc, LLM_ERRORS):
        return Classification("LLM_UNAVAILABLE", f"Ningún proveedor de LLM pudo responder: {exc}", context)
    if isinstance(exc, OutputParserException):
        return Classification("LLM_OUTPUT_INVALID", f"La respuesta del LLM no tiene el formato pedido: {exc}", context)
    return None


def classify_artifact(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
    """
    Un artefacto interno (config o CSV del workspace) que no se pudo leer: siempre es fatal.
      - config → `CONFIG_UNREADABLE`;
      - CSV    → `CSV_UNREADABLE`.
    """
    if not isinstance(exc, ArtifactReadError):
        return None
    context = {"path": exc.path, "detail": exc.detail}
    if exc.kind == "config":
        return Classification("CONFIG_UNREADABLE", str(exc), context)
    return Classification("CSV_UNREADABLE", str(exc), context)


def first_match(*classifiers: Classifier) -> Classifier:
    """Clasificador de un nodo que usa más de un servicio: gana el primero que reconoce la excepción."""
    def classify(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
        for classifier in classifiers:
            if (classification := classifier(exc, state)) is not None:
                return classification
        return None

    return classify


def dspace_classifier(code: str, message: str, service_errors: bool = False) -> Classifier:
    """
    Clasificador de un nodo de DSpace (`ValidateDspaceTarget`, `DryRunImport`, `ImportToDspace`).

    Esos nodos reportan sus errores de dominio ellos mismos (camino 1 de D9).
    Acá se reconocen:
      - el vencimiento de su `TimeoutPolicy`: la excepción se lanza fuera del nodo
        y el nodo no la puede capturar → `code`;
      - solo si `service_errors=True`, DSpace caído (`50X`, sin conexión, timeout de
        red) → `DSPACE_UNAVAILABLE`. El nodo deja escapar esos errores para que
        corra su `RetryPolicy` (D12).
    Cualquier otra excepción no se reconoce y la ejecución falla (D7).

    Args:
        code:    code del catálogo para el timeout.
        message: texto del error; se le agrega el detalle del timeout.
        service_errors: si el nodo deja escapar los errores de DSpace caído. En `ImportToDspace`
            (*pivot*) es False: el nodo decide si la importación pudo haber tenido efecto.
    """
    def classify(exc: BaseException, state: Mapping[str, Any]) -> Optional[Classification]:
        context = {"collection": state.get("dspace_collection") or "", "detail": str(exc)}
        if isinstance(exc, NodeTimeoutError):
            return Classification(code, f"{message} ({exc})", context)
        if service_errors and classify_dspace_error(exc) == "unavailable":
            response = getattr(exc, "response", None)
            return Classification(
                "DSPACE_UNAVAILABLE", f"DSpace no está disponible: {exc}",
                {**context, "http_status": getattr(response, "status_code", None)},
            )
        return None

    return classify
