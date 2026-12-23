"""
Nodos del subgrafo de Ingesta.

Responsable de normalizar distintas fuentes de entrada (CSV directo o
PDFs almacenados en MinIO) a un CSV de metadatos unificado que el resto
del pipeline pueda consumir.

Flujos soportados:
  - csv:       state["source_csv_path"] ya está definido → pasa directamente.
  - pdf_minio: descarga PDFs de MinIO, extrae metadatos vía el
               MetadataExtractorAgent y genera un CSV en el workspace.
"""

import asyncio
import contextlib
import csv
import logging
import os
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Optional

import certifi
import httpx
import urllib3
from minio import Minio
from minio.error import S3Error
from minio.helpers import check_bucket_name
from pydantic import BaseModel, ConfigDict, Field
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from packages.bulk_import.clients.metadata_extractor_client import parse_extractor_response
from packages.bulk_import.errors.classifiers import classify_pdf_item
from packages.bulk_import.errors.context import MAX_SAMPLE_ROWS
from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.profiles import phase_of, review_node_name
from packages.bulk_import.errors.recovery import RecoveryEvent, recovery_event, with_events
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.errors.review import FunctionOption
from packages.bulk_import.errors.transient import is_pdf_transient
from packages.bulk_import.nodes.termination_node import build_termination
from packages.bulk_import.state import State
from packages.bulk_import.utils.config import config
from packages.bulk_import.utils.hitl import HitlOption
from langsmith import traceable

logger = logging.getLogger(__name__)

_NODE = "PDFIngest"

# El extractor puede tardar en PDFs grandes; la conexión tiene que fallar rápido
_EXTRACTOR_TIMEOUT = httpx.Timeout(120.0, connect=5.0)

# Reintento por PDF (D-A1): solo lo transitorio, con backoff exponencial y jitter. Si se agota, el PDF
# va a la cuarentena y el lote sigue. `_PDF_RETRY_WAIT` es un atributo del módulo para que los tests
# no esperen de verdad
_PDF_MAX_ATTEMPTS = 3
_PDF_RETRY_WAIT = wait_exponential_jitter(initial=1, max=10)

# Columnas de `pdf_quarantine.csv`
_QUARANTINE_FIELDS = ["object", "code", "message", "detail", "http_status", "attempts"]

# Opciones fijas del endpoint /upload del extractor
_EXTRACTOR_FORM = {
    "normalization": "true",
    "type": "None",
    "deepanalyze": "false",
    "ocr": "false",
}


# ---------------------------------------------------------------------------
# Función de enrutamiento (usada como conditional_edge en el subgrafo)
# ---------------------------------------------------------------------------

def _build_minio_client() -> Minio:
    """
    Cliente de MinIO con timeouts y reintentos acotados (H5).

    El SDK trae por defecto 300 s de timeout de conexión y de lectura y 5
    reintentos: con MinIO caído, un solo `bucket_exists` tardaría minutos.
    Se arma el mismo `PoolManager` del SDK con valores de `config`.

    Raises:
        ValueError: si `MINIO_ENDPOINT` no está definido en el entorno (D10: no
            hay endpoint por defecto en el código; se define en el `.env`).
    """
    if not config.MINIO_ENDPOINT:
        raise ValueError("[PDFIngest] MINIO_ENDPOINT no está definido en el entorno (ej. 'localhost:9003').")
    http_client = urllib3.PoolManager(
        timeout=urllib3.Timeout(connect=config.MINIO_CONNECT_TIMEOUT, read=config.MINIO_READ_TIMEOUT),
        maxsize=10,
        cert_reqs="CERT_REQUIRED",
        ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
        retries=urllib3.Retry(total=config.MINIO_MAX_RETRIES, backoff_factor=0.2, status_forcelist=[500, 502, 503, 504]),
    )
    return Minio(
        config.MINIO_ENDPOINT,
        access_key=config.MINIO_ROOT_USER,
        secret_key=config.MINIO_ROOT_PASSWORD,
        secure=config.MINIO_SECURE,
        http_client=http_client,
    )


@contextlib.contextmanager
def _annotatable_s3_errors() -> Iterator[None]:
    """
    Permite que LangGraph anote los `S3Error` que escapan del nodo.

    El SDK congela esa excepción al crearla, y LangGraph le agrega una nota (`exc.add_note`) antes de
    reintentar o de llamar al `error_handler`. La nota falla con `AttributeError` y tapa al error
    original: no se reintenta ni se clasifica, y rompe la ejecución.
    """
    try:
        yield
    except S3Error as exc:
        object.__setattr__(exc, "_is_frozen", False)
        raise


def _is_valid_bucket_name(bucket: str) -> bool:
    """False si el SDK rechaza el nombre del bucket sin consultar a MinIO: ese bucket no puede existir."""
    try:
        check_bucket_name(bucket)
    except ValueError:
        return False
    return True


def route_input_source(state: State) -> str:
    """
    Determina el camino de ingesta según el tipo de fuente de entrada.

    Returns:
        "csv"       → fuente ya es un CSV, pasa directo al CrosswalkDedup.
        "pdf_minio" → PDFs en MinIO, requiere extracción de metadatos.
    """
    return state.get("input_source_type", "csv")


# ---------------------------------------------------------------------------
# Nodo de ingesta desde MinIO (pdf_minio)
# ---------------------------------------------------------------------------

@traceable(name="PDFIngest", run_type="chain")
async def pdf_ingest_node(state: State) -> dict[str, Any]:
    """
    Nodo PDFIngest — Descarga PDFs desde MinIO y extrae sus metadatos.

    Flujo interno:
      1. Lista los objetos PDF en minio_bucket/minio_prefix vía MinIO SDK.
      2. Para cada PDF, descarga el archivo en memoria.
      3. Envía el PDF a la API del Orchestrator para extracción de metadatos.
      4. Agrega todos los metadatos extraídos en un CSV y lo escribe en
         workspace_dir/source_from_pdfs.csv.
      5. Actualiza state["source_csv_path"] con la ruta al CSV generado.

    Concurrencia: el nodo corre en el event loop, así que no hace I/O bloqueante.
    El SDK de MinIO es síncrono y se llama con `asyncio.to_thread`; el extractor
    se consulta con `httpx.AsyncClient`. Los pasos 2 y 3 se hacen para hasta
    `PDF_INGEST_MAX_CONCURRENCY` PDFs a la vez, acotados con un semáforo.

    Errores (H4, H9):
      - No se indicó un bucket, no existe o su nombre no es válido → `MINIO_BUCKET_NOT_FOUND` (fatal).
      - No hay PDFs en el prefijo → `PDF_NONE_FOUND`: el operador cambia la ubicación, confirma
        el lote vacío o aborta (D3).
      - MinIO caído o con timeout al consultar el bucket → la excepción escapa: la `RetryPolicy`
        del nodo la reintenta y `classify_pdf_ingest` la traduce (H6, D13).
      - Credenciales rechazadas por MinIO o por el extractor, también durante un PDF → la
        excepción escapa y es fatal (`MINIO_AUTH_REJECTED`, `PDF_EXTRACTOR_AUTH_REJECTED`).
      - Un PDF que falla no es un error del nodo (D16). Primero se reintenta lo transitorio de
        ese PDF (D-A1); si sigue fallando, va con su code y su mensaje (`classify_pdf_item`) a
        `workspace_dir/pdf_quarantine.csv`. Solo si fallan todos → `PDF_ALL_FAILED` (fatal).
      - Un error no previsto (un bug) escapa y rompe la ejecución (nivel 3).

    Requiere en el estado:
      - workspace_dir:  directorio de trabajo del lote (creado por SetupWorkspace).
      - minio_bucket:   nombre del bucket de MinIO.
      - minio_prefix:   prefijo (carpeta) dentro del bucket (puede estar vacío).
    """
    workspace_dir = state["workspace_dir"]
    minio_bucket = state.get("minio_bucket", "")
    minio_prefix = state.get("minio_prefix", "")

    if not minio_bucket:
        message = "No se indicó un bucket de MinIO ('minio_bucket' está vacío)."
        logger.error("[PDFIngest] %s", message)
        return report(build_error("MINIO_BUCKET_NOT_FOUND", _NODE, message, bucket="", prefix=minio_prefix))

    output_csv_path = os.path.join(workspace_dir, "source_from_pdfs.csv")

    logger.info(
        "[PDFIngest] Iniciando ingesta desde MinIO. Bucket: '%s', Prefijo: '%s'",
        minio_bucket, minio_prefix,
    )

    # ── 1. Configurar MinIO Client ───────────────────────────────────────────
    minio_client = _build_minio_client()

    # Los errores de MinIO no se manejan acá (`_annotatable_s3_errors` los relanza): la `RetryPolicy` del nodo reintenta los transitorios
    # y `classify_pdf_ingest` traduce los conocidos a su code. El resto rompe la ejecución (D13).
    with _annotatable_s3_errors():
        exists = _is_valid_bucket_name(minio_bucket) and await asyncio.to_thread(minio_client.bucket_exists, minio_bucket)
    if not exists:
        message = f"El bucket '{minio_bucket}' no existe en MinIO."
        logger.error("[PDFIngest] %s", message)
        return report(build_error(
            "MINIO_BUCKET_NOT_FOUND", _NODE, message, bucket=minio_bucket, prefix=minio_prefix,
        ))

    # ── 2. Listar objetos PDF en el bucket ───────────────────────────────────
    logger.info("[PDFIngest] Listando PDFs en MinIO...")
    with _annotatable_s3_errors():
        pdf_paths = await asyncio.to_thread(_list_pdf_paths, minio_client, minio_bucket, minio_prefix)
    logger.info("[PDFIngest] PDFs encontrados: %d", len(pdf_paths))

    if not pdf_paths:
        # Puede ser un prefijo equivocado: lo confirma el operador en ErrorReview[PDFIngest] (D3)
        message = f"No hay PDFs en '{minio_bucket}/{minio_prefix}'."
        logger.warning("[PDFIngest] %s", message)
        return report(build_error("PDF_NONE_FOUND", _NODE, message, bucket=minio_bucket, prefix=minio_prefix))

    # ── 3. Extraer metadatos de cada PDF, con concurrencia acotada ───────────
    semaphore = asyncio.Semaphore(config.PDF_INGEST_MAX_CONCURRENCY)
    logger.info(
        "[PDFIngest] Extrayendo metadatos de %d PDFs (concurrencia máx: %d)...",
        len(pdf_paths), config.PDF_INGEST_MAX_CONCURRENCY,
    )

    async with httpx.AsyncClient(
        timeout=_EXTRACTOR_TIMEOUT,
        headers={"Authorization": f"Bearer {config.METADATA_EXTRACTOR_API_KEY}"},
    ) as http:
        # `_gather_all` devuelve los resultados en el orden de `pdf_paths`: el CSV conserva el orden del bucket
        outcomes = await _gather_all([
            _ingest_pdf(minio_client, http, semaphore, minio_bucket, pdf_path)
            for pdf_path in pdf_paths
        ])

    all_metadata = [outcome.record for outcome in outcomes if outcome.record is not None]
    failures = [outcome.failure for outcome in outcomes if outcome.failure is not None]

    quarantine_path = await asyncio.to_thread(_write_quarantine_csv, failures, workspace_dir) if failures else None
    events = _item_recovery_events(outcomes)

    if not all_metadata:
        message = f"No se pudo extraer ninguno de los {len(pdf_paths)} PDFs del lote."
        logger.error("[PDFIngest] %s Cuarentena: '%s'", message, quarantine_path)
        return with_events(report(build_error(
            "PDF_ALL_FAILED", _NODE, message,
            bucket=minio_bucket, prefix=minio_prefix, total=len(pdf_paths), failed=len(failures),
            quarantine_path=quarantine_path,
            sample=[{key: f[key] for key in ("object", "code", "message")} for f in failures[:MAX_SAMPLE_ROWS]],
        )), events)

    await asyncio.to_thread(_write_metadata_csv, all_metadata, output_csv_path)

    logger.info(
        "[PDFIngest] Completado. %d PDFs procesados, %d en cuarentena. CSV: '%s'",
        len(all_metadata), len(failures), output_csv_path,
    )

    return with_events({"source_csv_path": output_csv_path, "pdf_quarantine_path": quarantine_path}, events)


# ---------------------------------------------------------------------------
# Helpers de la ingesta de PDFs
# ---------------------------------------------------------------------------

def _list_pdf_paths(minio_client: Minio, bucket: str, prefix: str) -> list[str]:
    """
    Lista los PDFs de `bucket/prefix`.

    `list_objects` devuelve un generador perezoso que hace los requests al
    iterarlo, así que esta función entera se corre en un hilo.
    """
    objects = minio_client.list_objects(bucket, prefix=prefix, recursive=True)
    return [obj.object_name for obj in objects if obj.object_name.lower().endswith(".pdf")]


def _download_pdf(minio_client: Minio, bucket: str, pdf_path: str) -> bytes:
    """Descarga un PDF de MinIO en memoria (síncrono: se corre en un hilo)."""
    response = minio_client.get_object(bucket, pdf_path)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


async def _extract_metadata(http: httpx.AsyncClient, filename: str, file_bytes: bytes) -> dict[str, Any]:
    """
    Envía un PDF al extractor de metadatos y devuelve el campo `data` de la respuesta.

    Raises:
        httpx.HTTPStatusError: credenciales rechazadas o status transitorio.
        MetadataExtractorError: el extractor no pudo procesar ese PDF.
    """
    api_resp = await http.post(
        f"{config.METADATA_EXTRACTOR_API_URL}/upload",
        files={"file": (filename, file_bytes)},
        data=_EXTRACTOR_FORM,
    )
    return parse_extractor_response(api_resp)


@dataclass(frozen=True)
class _PdfOutcome:
    """Resultado de un PDF: su registro, o la falla con la que va a la cuarentena."""

    record: Optional[dict[str, str]] = None
    failure: Optional[dict[str, Any]] = None
    attempts: int = 1


async def _download_and_extract(
    minio_client: Minio, http: httpx.AsyncClient, bucket: str, pdf_path: str,
) -> dict[str, Any]:
    """Un intento: descarga el PDF y lo manda al extractor."""
    with _annotatable_s3_errors():
        file_bytes = await asyncio.to_thread(_download_pdf, minio_client, bucket, pdf_path)
    filename = os.path.basename(pdf_path) or "document.pdf"
    return await _extract_metadata(http, filename, file_bytes)


async def _ingest_pdf(
    minio_client: Minio,
    http: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    bucket: str,
    pdf_path: str,
) -> _PdfOutcome:
    """
    Descarga un PDF y extrae sus metadatos, reintentando lo transitorio (D-A1).

    - Se extrajo → `_PdfOutcome(record=...)`.
    - Falla del PDF que reconoce `classify_pdf_item` (después de los reintentos, si era
      transitoria) → `_PdfOutcome(failure=...)`: va a la cuarentena y el lote sigue.
    - Cualquier otra excepción (credenciales, un bug) escapa: no es un problema de ese PDF.

    El semáforo cubre la descarga y la extracción, así que como mucho hay
    `PDF_INGEST_MAX_CONCURRENCY` PDFs en memoria a la vez.
    """
    async with semaphore:
        logger.info("[PDFIngest] Procesando: %s", pdf_path)
        attempts = 0
        try:
            async for attempt in AsyncRetrying(
                retry=retry_if_exception(is_pdf_transient),
                stop=stop_after_attempt(_PDF_MAX_ATTEMPTS),
                wait=_PDF_RETRY_WAIT,
                reraise=True,
            ):
                with attempt:
                    attempts = attempt.retry_state.attempt_number
                    metadata = await _download_and_extract(minio_client, http, bucket, pdf_path)
        except Exception as exc:
            item_failure = classify_pdf_item(exc)
            if item_failure is None:
                raise
            logger.error(
                "[PDFIngest] '%s' a la cuarentena (%s, %d intento(s)): %s",
                pdf_path, item_failure.code, attempts, item_failure.detail,
            )
            return _PdfOutcome(
                failure={
                    "object": pdf_path,
                    "code": item_failure.code,
                    "message": item_failure.message,
                    "detail": item_failure.detail,
                    "http_status": item_failure.http_status,
                    "attempts": attempts,
                },
                attempts=attempts,
            )
        # Fuera del `try`: un bug al mapear la respuesta no es una falla del PDF (nivel 3)
        return _PdfOutcome(record=_map_metadata(pdf_path, metadata), attempts=attempts)


def _item_recovery_events(outcomes: list[_PdfOutcome]) -> list[RecoveryEvent]:
    """
    Nivel 0 por PDF (D-E): `resolved` si se extrajo después de reintentar, `quarantined` si fue a la
    cuarentena. Un PDF que salió en el primer intento no tuvo nada que recuperar.
    """
    events = []
    for outcome in outcomes:
        if outcome.failure is not None:
            events.append(recovery_event(
                _NODE, 0, "quarantined", outcome.failure["code"], attempts=outcome.attempts,
            ))
        elif outcome.attempts > 1:
            events.append(recovery_event(_NODE, 0, "resolved", attempts=outcome.attempts))
    return events


async def _gather_all(coros: list[Any]) -> list[_PdfOutcome]:
    """
    `asyncio.gather` que cancela los PDFs en vuelo si uno escapa (credenciales, un bug).

    `gather` no cancela a los demás: seguirían descargando y llamando al extractor con el nodo
    ya terminado. Mismo patrón que `CurationOrchestrator` (`curation_nodes.py`).
    """
    tasks = [asyncio.ensure_future(coro) for coro in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _map_metadata(pdf_path: str, metadata: dict[str, Any]) -> dict[str, str]:
    """Traduce la respuesta del extractor a las columnas del CSV de origen."""
    creator_val = metadata.get("creator", [])
    creator_list = [creator_val] if isinstance(creator_val, str) else list(creator_val)
    director_val = metadata.get("director", [])
    director_list = [director_val] if isinstance(director_val, str) else list(director_val)

    return {
        "id": pdf_path,
        "title": metadata.get("title", ""),
        "author": "|".join(creator_list),
        "director": "|".join(director_list),
        "description": metadata.get("abstract", ""),
        "date": metadata.get("date", ""),
        "type": metadata.get("type", ""),
        "subject": metadata.get("subject", ""),
        "issn": metadata.get("issn", ""),
        "isbn": metadata.get("isbn", ""),
        "doi": metadata.get("doi", ""),
        "citation": metadata.get("originPlaceInfo", ""),
        "rights": metadata.get("rights", ""),
        "rightsurl": metadata.get("rightsurl", ""),
    }


def _write_quarantine_csv(failures: list[dict[str, Any]], workspace_dir: str) -> str:
    """
    Escribe los PDFs que no se pudieron extraer, para revisarlos fuera del grafo (D16).

    Cada fila lleva el code de la falla (`classify_pdf_item`), un mensaje legible, el detalle
    técnico, el status HTTP si hubo uno y cuántos intentos se hicieron.
    """
    path = os.path.join(workspace_dir, "pdf_quarantine.csv")
    os.makedirs(workspace_dir, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_QUARANTINE_FIELDS)
        writer.writeheader()
        writer.writerows(failures)
    logger.warning("[PDFIngest] %d PDF(s) en cuarentena → '%s'", len(failures), path)
    return path


def _write_metadata_csv(records: list[dict], output_path: str) -> None:
    """Escribe la lista de metadatos en un archivo CSV."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    if not records:
        _write_empty_csv(output_path)
        return

    # Unión de todas las claves presentes para usar como header
    all_keys: list[str] = []
    for record in records:
        for key in record:
            if key not in all_keys:
                all_keys.append(key)

    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=all_keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)


def _write_empty_csv(output_path: str) -> None:
    """Escribe un CSV vacío con un header mínimo."""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["title", "author", "year", "doi", "source_file"])


# ---------------------------------------------------------------------------
# Opciones de ErrorReview[PDFIngest] para PDF_NONE_FOUND (D3)
# ---------------------------------------------------------------------------

class ChangeLocationFields(BaseModel):
    """Campos de la opción `change_location`: dónde buscar los PDFs."""

    model_config = ConfigDict(extra="forbid")

    minio_prefix: str = Field(default="", title="Prefijo (carpeta) dentro del bucket")
    minio_bucket: Optional[str] = Field(default=None, min_length=1, title="Bucket (vacío: el mismo)")


def _change_location(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """Corrige la ubicación que lee PDFIngest, el nodo al que vuelve la opción (regla de datos de D21)."""
    update: dict[str, Any] = {**clear_error(err.node), "minio_prefix": values.get("minio_prefix") or ""}
    if values.get("minio_bucket"):
        update["minio_bucket"] = values["minio_bucket"]
    return update


def _confirm_empty(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """El operador confirma que el lote no tiene PDFs: finalización `empty_batch` (no es un error)."""
    location = f"{err.context.get('bucket', '')}/{err.context.get('prefix', '')}"
    return {
        **clear_error(err.node),
        "termination": build_termination(
            "empty_batch", "EMPTY_BATCH", phase_of(err.node), review_node_name(err.node),
            f"El operador confirmó que no hay PDFs para importar en '{location}'.",
        ),
    }


CHANGE_LOCATION = FunctionOption(
    HitlOption(
        id="change_location", label="Buscar en otro prefijo o bucket",
        description="Vuelve a listar los PDFs en la ubicación indicada.", intent="primary",
        fields=ChangeLocationFields,
    ),
    _change_location,
)
"""Opción `change_location` de `ErrorReview[PDFIngest]`."""

CONFIRM_EMPTY = FunctionOption(
    HitlOption(
        id="confirm_empty", label="No hay PDFs: terminar sin importar",
        description="El lote termina como completado, sin ítems.",
    ),
    _confirm_empty,
)
"""Opción `confirm_empty` de `ErrorReview[PDFIngest]`."""
