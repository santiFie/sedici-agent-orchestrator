"""
Acceso a DSpace para la importación del SAF (hallazgo H2).

Es la única capa que hace I/O contra DSpace en la fase de exportación. Los nodos
de validación, dry-run e importación (core/nodes/dspace_target_node.py y
core/nodes/import_node.py) solo deciden qué hacer con lo que esta capa devuelve.

Responsabilidades:
  - Leer las credenciales del `.env` **en cada intento**, para que el operador
    pueda corregirlas durante un HITL sin reiniciar el servidor.
  - Clasificar las excepciones de DSpace en categorías que el flujo sabe manejar.
  - Lanzar un proceso de importación (dry-run o definitivo) y esperar su resultado.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Literal, Optional

import requests
from dotenv import dotenv_values

logger = logging.getLogger(__name__)

# .env de la raíz del proyecto (el mismo que carga langgraph.json)
_ENV_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))

_DEFAULT_BASE_URL = "http://localhost:8080/server"

# Parámetros del script de importación de DSpace
_PARAM_ADD                = {"name": "-a", "value": ""}
_PARAM_VALIDATE_ONLY      = {"name": "-v", "value": ""}
_PARAM_EXCLUDE_BITSTREAMS = {"name": "-x", "value": ""}

# Nombre del ZIP que se envía al servidor
_ZIP_FILENAME = "saf_import.zip"

# Timeout del polling de importación en segundos
_IMPORT_POLL_TIMEOUT = 300

# Líneas finales del log que se conservan cuando el proceso falla
_LOG_EXCERPT_LINES = 20

DSpaceErrorKind = Literal["auth", "not_found", "rejected", "unavailable"]


@dataclass(frozen=True)
class DSpaceCredentials:
    """Credenciales de DSpace leídas en el momento del intento."""
    base_url: str
    email: str
    password: str


@dataclass
class DSpaceImportConfig:
    """Configuración inmutable para una operación de importación a DSpace."""
    saf_dir: str
    collection: str
    mapfile_path: str
    validate_only: bool = False
    exclude_bitstreams: bool = True

    def build_parameters(self) -> list[dict]:
        """Construye la lista de parámetros del script de importación."""
        params = [
            _PARAM_ADD,
            {"name": "-z", "value": _ZIP_FILENAME},
            {"name": "-c", "value": self.collection},
        ]
        if self.validate_only:
            params.append(_PARAM_VALIDATE_ONLY)
        if self.exclude_bitstreams:
            params.append(_PARAM_EXCLUDE_BITSTREAMS)
        return params


@dataclass
class ImportRun:
    """
    Resultado de un proceso de importación ya lanzado.

    `status` es "UNKNOWN" cuando no se sabe cómo terminó el proceso (sin
    processId, timeout o error del polling): DSpace pudo haber importado ítems.
    """
    status: Literal["COMPLETED", "FAILED", "UNKNOWN"]
    process_id: Optional[str]
    detail: str
    mapfile: Optional[str] = None


class MissingCredentialsError(PermissionError):
    """DSPACE_EMAIL o DSPACE_PASSWORD no están definidos."""


# ---------------------------------------------------------------------------
# Credenciales y conexión
# ---------------------------------------------------------------------------

def read_dspace_credentials(env_path: Optional[str] = None) -> DSpaceCredentials:
    """
    Lee las credenciales de DSpace en el momento de la llamada.

    El `.env` tiene prioridad sobre `os.environ`: `langgraph dev` carga el `.env`
    en el entorno al arrancar y un `load_dotenv()` posterior no pisa esos valores,
    así que una corrección del operador solo se vería leyendo el archivo de nuevo.
    Si una clave no está en el archivo (por ejemplo, en Docker), se usa el entorno.
    """
    env_path = env_path or _ENV_PATH
    file_values = dotenv_values(env_path) if os.path.isfile(env_path) else {}

    def _get(key: str, default: str = "") -> str:
        return (file_values.get(key) or os.environ.get(key) or default).strip()

    base_url = _get("DSPACE_BASE_URL", _DEFAULT_BASE_URL).rstrip("/")
    return DSpaceCredentials(
        base_url=base_url.replace("host.docker.internal", "localhost"),
        email=_get("DSPACE_EMAIL"),
        password=_get("DSPACE_PASSWORD"),
    )


def connect_dspace(credentials: DSpaceCredentials):
    """
    Crea un DSpaceClient autenticado.

    Raises:
        MissingCredentialsError: si faltan el email o la contraseña.
        PermissionError: si DSpace rechaza el login (401).
        requests.RequestException: errores HTTP o de conexión.
    """
    from mcps.dspace_mcp.src.dspace_client import DSpaceClient

    if not credentials.email or not credentials.password:
        raise MissingCredentialsError(
            "DSPACE_EMAIL y DSPACE_PASSWORD deben estar definidos en el archivo .env."
        )
    client = DSpaceClient(credentials.base_url, credentials.email, credentials.password)
    client.login()
    return client


def fetch_collection(client, collection_uuid: str) -> dict:
    """Devuelve la colección `collection_uuid` (lanza requests.HTTPError si no existe)."""
    return client.get(f"/api/core/collections/{collection_uuid}")


def classify_dspace_error(exc: BaseException) -> Optional[DSpaceErrorKind]:
    """
    Clasifica una excepción de DSpace.

      - "auth":        login rechazado, credenciales faltantes, 401 o 403.
      - "not_found":   404.
      - "rejected":    cualquier otro 4XX.
      - "unavailable": 50X, error de conexión o timeout.
      - None:          no es un error de DSpace conocido (el llamador lo relanza).
    """
    if isinstance(exc, PermissionError):
        return "auth"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        if status in (401, 403):
            return "auth"
        if status == 404:
            return "not_found"
        if status >= 500:
            return "unavailable"
        if 400 <= status < 500:
            return "rejected"
        return None
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return "unavailable"
    return None


# ---------------------------------------------------------------------------
# Proceso de importación
# ---------------------------------------------------------------------------

def run_import_process(client, cfg: DSpaceImportConfig) -> ImportRun:
    """
    Comprime el SAF, lanza el proceso de importación y espera su resultado.

    Raises:
        requests.RequestException: si falla el lanzamiento del proceso. Los
            errores posteriores (polling, descargas) se reportan como "UNKNOWN".
    """
    from mcps.dspace_mcp.src.tools.import_tools import (
        _download_file_by_type,
        _get_process_files,
        _launch_import_process,
        _poll_until_done,
        _zip_saf_directory,
    )

    zip_bytes = _zip_saf_directory(cfg.saf_dir)
    logger.info("[DSpaceImport] ZIP generado: %d bytes (validate_only=%s)", len(zip_bytes), cfg.validate_only)

    proc_data = _launch_import_process(client, zip_bytes, _ZIP_FILENAME, cfg.build_parameters())
    process_id = str(proc_data.get("processId") or "")
    if not process_id:
        return ImportRun("UNKNOWN", None, f"DSpace no devolvió un processId. Respuesta: {proc_data}")

    logger.info("[DSpaceImport] Proceso iniciado con id=%s", process_id)
    final_proc = _poll_until_done(client, process_id, timeout=_IMPORT_POLL_TIMEOUT)
    if "error" in final_proc:
        return ImportRun("UNKNOWN", process_id, final_proc["error"])

    final_status = final_proc.get("processStatus", "UNKNOWN")
    output_files = _get_process_files(client, process_id)
    mapfile = _download_file_by_type(client, output_files, "mapfile")

    if final_status == "COMPLETED":
        return ImportRun("COMPLETED", process_id, "Proceso completado", mapfile)
    if final_status == "FAILED":
        log_content = _download_file_by_type(client, output_files, "log")
        return ImportRun("FAILED", process_id, _log_excerpt(log_content), mapfile)
    return ImportRun("UNKNOWN", process_id, f"Estado final inesperado: {final_status}", mapfile)


def _log_excerpt(log_content: Optional[str]) -> str:
    """Devuelve las últimas líneas del log de un proceso fallido."""
    if not log_content:
        return "El proceso falló y DSpace no devolvió un log."
    return "\n".join(log_content.splitlines()[-_LOG_EXCERPT_LINES:])
