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
import csv
import json
import logging
import os
from typing import Any

import certifi
import httpx
import urllib3
from minio import Minio

from core.errors.context import MAX_SAMPLE_ROWS
from core.errors.report import build_error, report
from core.state import State
from core.utils.config import config
from langsmith import traceable

logger = logging.getLogger(__name__)

_NODE = "PDFIngest"

# El extractor puede tardar en PDFs grandes; la conexión tiene que fallar rápido
_EXTRACTOR_TIMEOUT = httpx.Timeout(120.0, connect=5.0)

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
    """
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

    Errores (H4):
      - El bucket no existe → `MINIO_BUCKET_NOT_FOUND` (fatal).
      - No se puede listar el bucket → `MINIO_LIST_FAILED` (queda abierto).
      - Un PDF que falla no es un error del nodo (D16): va a la cuarentena
        `workspace_dir/pdf_quarantine.csv` para una revisión fuera del grafo.
        Solo si fallan todos → `PDF_ALL_FAILED` (fatal).

    Requiere en el estado:
      - workspace_dir:  directorio de trabajo del lote (creado por SetupWorkspace).
      - minio_bucket:   nombre del bucket de MinIO.
      - minio_prefix:   prefijo (carpeta) dentro del bucket (puede estar vacío).

    Raises:
        ValueError: si minio_bucket no está definido en el estado.
    """
    workspace_dir = state["workspace_dir"]
    minio_bucket = state.get("minio_bucket", "")
    minio_prefix = state.get("minio_prefix", "")

    if not minio_bucket:
        raise ValueError("[PDFIngest] 'minio_bucket' no está definido en el estado.")

    output_csv_path = os.path.join(workspace_dir, "source_from_pdfs.csv")

    logger.info(
        "[PDFIngest] Iniciando ingesta desde MinIO. Bucket: '%s', Prefijo: '%s'",
        minio_bucket, minio_prefix,
    )

    # ── 1. Configurar MinIO Client ───────────────────────────────────────────
    minio_client = _build_minio_client()

    # Verificar existencia del bucket. Un corte de red o un timeout acá es transitorio,
    # no un bucket inexistente: queda como `MINIO_LIST_FAILED`
    try:
        bucket_exists = await asyncio.to_thread(minio_client.bucket_exists, minio_bucket)
    except Exception as exc:
        logger.error("[PDFIngest] Error al verificar el bucket en MinIO: %s", exc)
        return report(build_error(
            "MINIO_LIST_FAILED", _NODE, f"No se pudo verificar el bucket '{minio_bucket}': {exc}",
            bucket=minio_bucket, prefix=minio_prefix, detail=str(exc),
        ))
    if not bucket_exists:
        message = f"El bucket '{minio_bucket}' no existe en MinIO."
        logger.error("[PDFIngest] %s", message)
        return report(build_error(
            "MINIO_BUCKET_NOT_FOUND", _NODE, message, bucket=minio_bucket, prefix=minio_prefix,
        ))

    # ── 2. Listar objetos PDF en el bucket ───────────────────────────────────
    logger.info("[PDFIngest] Listando PDFs en MinIO...")

    try:
        pdf_paths = await asyncio.to_thread(_list_pdf_paths, minio_client, minio_bucket, minio_prefix)
    except Exception as exc:
        logger.error("[PDFIngest] Error al listar objetos en MinIO: %s", exc)
        return report(build_error(
            "MINIO_LIST_FAILED", _NODE, f"No se pudo listar el bucket '{minio_bucket}': {exc}",
            bucket=minio_bucket, prefix=minio_prefix, detail=str(exc),
        ))

    logger.info("[PDFIngest] PDFs encontrados: %d", len(pdf_paths))

    if not pdf_paths:
        logger.warning("[PDFIngest] No se encontraron PDFs. Se devuelve CSV vacío.")
        await asyncio.to_thread(_write_empty_csv, output_csv_path)
        return {"source_csv_path": output_csv_path}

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
        # `gather` devuelve los resultados en el orden de `pdf_paths`: el CSV conserva el orden del bucket
        outcomes = await asyncio.gather(*(
            _ingest_pdf(minio_client, http, semaphore, minio_bucket, pdf_path)
            for pdf_path in pdf_paths
        ))

    all_metadata = [record for record, _ in outcomes if record is not None]
    failures = [failure for _, failure in outcomes if failure is not None]

    quarantine_path = await asyncio.to_thread(_write_quarantine_csv, failures, workspace_dir) if failures else None

    if not all_metadata:
        message = f"No se pudo extraer ninguno de los {len(pdf_paths)} PDFs del lote."
        logger.error("[PDFIngest] %s Cuarentena: '%s'", message, quarantine_path)
        return report(build_error(
            "PDF_ALL_FAILED", _NODE, message,
            bucket=minio_bucket, prefix=minio_prefix, total=len(pdf_paths), failed=len(failures),
            quarantine_path=quarantine_path, sample=failures[:MAX_SAMPLE_ROWS],
        ))

    await asyncio.to_thread(_write_metadata_csv, all_metadata, output_csv_path)

    logger.info(
        "[PDFIngest] Completado. %d PDFs procesados, %d en cuarentena. CSV: '%s'",
        len(all_metadata), len(failures), output_csv_path,
    )

    return {"source_csv_path": output_csv_path, "pdf_quarantine_path": quarantine_path}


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
    """Envía un PDF al extractor de metadatos y devuelve el campo `data` de la respuesta."""
    api_resp = await http.post(
        f"{config.METADATA_EXTRACTOR_API_URL}/upload",
        files={"file": (filename, file_bytes)},
        data=_EXTRACTOR_FORM,
    )
    api_resp.raise_for_status()
    return api_resp.json()["data"]


async def _ingest_pdf(
    minio_client: Minio,
    http: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    bucket: str,
    pdf_path: str,
) -> tuple[dict | None, dict[str, str] | None]:
    """
    Descarga un PDF y extrae sus metadatos.

    Devuelve `(registro, None)` si se extrajo o `(None, falla)` si no. Nunca
    lanza: una falla de un PDF no debe cancelar a los demás del `gather`.
    El semáforo cubre la descarga y la extracción, así que como mucho hay
    `PDF_INGEST_MAX_CONCURRENCY` PDFs en memoria a la vez.
    """
    async with semaphore:
        logger.info("[PDFIngest] Procesando: %s", pdf_path)
        try:
            file_bytes = await asyncio.to_thread(_download_pdf, minio_client, bucket, pdf_path)
            filename = os.path.basename(pdf_path) or "document.pdf"
            metadata = await _extract_metadata(http, filename, file_bytes)
            return _map_metadata(pdf_path, metadata), None
        except Exception as exc:
            logger.error("[PDFIngest] Error procesando '%s': %s", pdf_path, exc)
            return None, {"object": pdf_path, "error": str(exc)}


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


def _write_quarantine_csv(failures: list[dict[str, str]], workspace_dir: str) -> str:
    """Escribe los PDFs que no se pudieron extraer, para revisarlos fuera del grafo (D16)."""
    path = os.path.join(workspace_dir, "pdf_quarantine.csv")
    os.makedirs(workspace_dir, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["object", "error"])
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
