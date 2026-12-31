"""
Importación de un paquete SAF en DSpace, sin importar dos veces el mismo lote (spec 020).

La importación definitiva no se puede deshacer. `SafImporter.import_batch` la protege con un
registro de envío en el workspace (`import_launch_<identidad del lote>.json`):

  login → armar el ZIP → crear el registro → enviar → guardar el id del proceso → esperar → mapfile

Si el proceso que importa muere en cualquier punto y la operación se repite, el registro decide:

  - no hay registro             → no se envió nada: se envía.
  - registro con id de proceso  → se espera ese proceso y se informa su resultado real.
  - registro sin id             → no se sabe si DSpace recibió el lote: `UNKNOWN`, sin reenviarlo.

El registro solo se borra si DSpace rechazó el pedido de forma explícita. Ante la duda, el resultado
es `UNKNOWN`: alguien tiene que mirar en DSpace antes de reintentar.

Todo es síncrono: quien lo use desde código async lo corre en un hilo.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, ValidationError

from packages.clients.dspace import SERVICE, DSpaceClient, Timeout
from packages.clients.errors import (
    AuthRejected,
    JobTimedOut,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceError,
    ServiceFailed,
    ServiceUnavailable,
)
from packages.clients.job_record import fingerprint_files

logger = logging.getLogger(__name__)

_ZIP_FILENAME = "saf_import.zip"
_RECORD_NAME = "import_launch_{batch}.json"

# Plazos en segundos, desde el inicio de la operación salvo `_PROCESS_TIMEOUT`. El nodo del pipeline
# corta a los 420: si la espera llegara hasta ahí, el error saldría sin el id del proceso (D6)
_PROCESS_TIMEOUT = 300.0
_WAIT_LIMIT = 345.0
_DOWNLOAD_LIMIT = 400.0
_POLL_INTERVAL = 3.0
_SHORT_TIMEOUT: Timeout = (5.0, 10.0)

_RUNNING_STATUSES = frozenset({"SCHEDULED", "RUNNING"})
_LOG_EXCERPT_LINES = 20

# Respuestas al envío que prueban que DSpace no lo procesó. Cualquier otra deja la duda
_REJECTIONS: tuple[type[ServiceError], ...] = (AuthRejected, RequestRejected, ResourceNotFound, ProtocolMismatch)


@dataclass(frozen=True)
class SafBatch:
    """
    Lote a importar: un paquete SAF y su colección destino.

    Raises:
        ValueError: `collection` no es un UUID.
        FileNotFoundError: no existe `saf_dir`.
    """

    saf_dir: str
    collection: str
    exclude_bitstreams: bool = True

    def __post_init__(self) -> None:
        uuid.UUID(self.collection)
        if not os.path.isdir(self.saf_dir):
            raise FileNotFoundError(f"Directorio SAF no encontrado: '{self.saf_dir}'")

    def identity(self) -> str:
        """Hash de la colección y de los nombres y el contenido del SAF."""
        paths = sorted(os.path.join(root, name) for root, _, names in os.walk(self.saf_dir) for name in names)
        relative = [os.path.relpath(path, self.saf_dir) for path in paths]
        identity = json.dumps([self.collection, relative, fingerprint_files(paths)])
        return hashlib.sha256(identity.encode()).hexdigest()[:16]

    def parameters(self, *, validate_only: bool) -> list[dict[str, str]]:
        """Parámetros del script `import` de DSpace."""
        parameters = [
            {"name": "-a", "value": ""},
            {"name": "-z", "value": _ZIP_FILENAME},
            {"name": "-c", "value": self.collection},
        ]
        if validate_only:
            parameters.append({"name": "-v", "value": ""})
        if self.exclude_bitstreams:
            parameters.append({"name": "-x", "value": ""})
        return parameters


class ImportLaunch(BaseModel):
    """
    Registro de que un lote ya se envió a DSpace.

    `base_url` y `process_id` son opcionales porque los registros anteriores a la spec 020 no los
    tienen, y porque el id se conoce después de enviar.
    """

    model_config = ConfigDict(frozen=True)

    launched_at: datetime
    collection: str
    saf_dir: str
    base_url: Optional[str] = None
    process_id: Optional[str] = None


@dataclass(frozen=True)
class ImportResult:
    """
    Resultado de una importación o de una prueba en seco.

    `UNKNOWN` significa que no se sabe cómo terminó: DSpace pudo haber importado ítems.
    """

    status: Literal["COMPLETED", "FAILED", "UNKNOWN"]
    detail: str
    process_id: Optional[str] = None
    mapfile: Optional[str] = None


class _LaunchStore:
    """
    Lee y escribe el registro de envío de un lote.

    A diferencia de `JobRecordStore`, un error al crearlo no se ignora: sin el registro no hay
    protección contra una segunda importación.
    """

    def __init__(self, workspace: str, batch: SafBatch) -> None:
        self.path = os.path.join(workspace, _RECORD_NAME.format(batch=batch.identity()))

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def create(self, launch: ImportLaunch) -> None:
        """
        Crea el registro y lo baja a disco antes de volver.

        Raises:
            FileExistsError: el lote ya se había enviado.
            OSError: no se pudo escribir (no queda un registro a medias).
        """
        with open(self.path, "x", encoding="utf-8") as fh:
            try:
                _write_durably(fh, launch.model_dump_json(indent=2))
            except OSError:
                os.remove(self.path)
                raise

    def update(self, launch: ImportLaunch) -> None:
        """Reemplaza el registro de forma atómica: nunca queda ilegible ni desaparece."""
        temp_path = f"{self.path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as fh:
            _write_durably(fh, launch.model_dump_json(indent=2))
        os.replace(temp_path, self.path)

    def load(self) -> Optional[ImportLaunch]:
        """El registro, o None si no se puede leer o interpretar. Igual cuenta como enviado."""
        try:
            with open(self.path, encoding="utf-8") as fh:
                return ImportLaunch.model_validate_json(fh.read())
        except (OSError, UnicodeDecodeError, ValidationError) as exc:
            logger.warning("[DSpaceImport] Registro de envío ilegible '%s': %s", self.path, exc)
            return None

    def remove(self) -> None:
        try:
            os.remove(self.path)
        except OSError as exc:
            logger.warning("[DSpaceImport] No se pudo borrar el registro de envío '%s': %s", self.path, exc)


class SafImporter:
    """Prueba en seco e importación definitiva de un lote."""

    def __init__(self, client: DSpaceClient) -> None:
        self._client = client

    def dry_run(self, batch: SafBatch) -> ImportResult:
        """
        Valida el lote en DSpace (`-v`) sin importar nada. Se puede repetir: no deja registro.

        Raises:
            ServiceError: falló el login o el envío; o, durante la espera, DSpace dejó de responder
                hasta vencer el plazo o rechazó las credenciales. Repetir la prueba no tiene efectos,
                así que decide quien la pidió. Las demás fallas van en el resultado.
        """
        started = time.monotonic()
        self._client.login()
        process = self._client.launch_script(
            "import", batch.parameters(validate_only=True), upload=(_ZIP_FILENAME, zip_saf(batch.saf_dir)),
        )
        process_id = _process_id(process)
        if process_id is None:
            return ImportResult("UNKNOWN", f"DSpace no devolvió el id del proceso. Respuesta: {process}")
        try:
            process = self._wait(process_id, started)
        except AuthRejected:
            raise
        except ServiceError as exc:
            if isinstance(exc, JobTimedOut) and isinstance(exc.__cause__, ServiceError):
                raise exc.__cause__  # no es un proceso lento: DSpace no responde
            return _unconfirmed(process_id, exc)
        return self._result(process_id, process, started, wants_mapfile=False)

    def import_batch(self, batch: SafBatch, *, workspace: str, mapfile_path: Optional[str] = None) -> ImportResult:
        """
        Importa el lote en DSpace. Lo envía como máximo una vez por `workspace`.

        Nunca lanza un `ServiceError`: toda falla del servicio es un `ImportResult`. Una excepción
        inesperada se propaga y, si el lote ya se había enviado, el registro queda.

        Args:
            workspace:    directorio donde vive el registro de envío.
            mapfile_path: dónde guardar el mapfile, si DSpace lo entrega.
        """
        started = time.monotonic()
        store = _LaunchStore(workspace, batch)
        if store.exists():
            return self._resume(store, started, mapfile_path)

        # Todo lo que puede fallar sin efectos va antes del registro
        try:
            self._client.login()
        except ServiceError as exc:
            return ImportResult("FAILED", f"No se pudo iniciar sesión en DSpace; no se envió nada. {exc}")
        try:
            content = zip_saf(batch.saf_dir)
        except OSError as exc:
            return ImportResult("FAILED", f"No se pudo comprimir el paquete SAF; no se envió nada: {exc}")

        launch = ImportLaunch(
            launched_at=datetime.now(timezone.utc),
            collection=batch.collection,
            saf_dir=batch.saf_dir,
            base_url=self._client.base_url,
        )
        try:
            store.create(launch)
        except FileExistsError:
            return self._resume(store, started, mapfile_path)
        except OSError as exc:
            return ImportResult(
                "FAILED", f"No se envió la importación porque no se pudo escribir el registro '{store.path}': {exc}",
            )

        try:
            process = self._client.launch_script(
                "import", batch.parameters(validate_only=False), upload=(_ZIP_FILENAME, content),
            )
        except _REJECTIONS as exc:
            store.remove()
            return ImportResult("FAILED", f"DSpace rechazó la importación. {exc}")
        except ServiceError as exc:
            return ImportResult(
                "UNKNOWN",
                f"Se perdió la respuesta de DSpace al enviar la importación. {exc} "
                "Verificar en DSpace si se crearon ítems antes de reintentar.",
            )

        process_id = _process_id(process)
        if process_id is None:
            return ImportResult(
                "UNKNOWN",
                f"DSpace aceptó la importación pero no devolvió el id del proceso. Respuesta: {process}. "
                "Verificar en DSpace si se crearon ítems antes de reintentar.",
            )
        try:
            store.update(launch.model_copy(update={"process_id": process_id}))
        except OSError as exc:
            logger.warning(
                "[DSpaceImport] No se pudo guardar el id del proceso %s en '%s': %s", process_id, store.path, exc,
            )
        return self._follow(process_id, started, mapfile_path=mapfile_path)

    def _resume(self, store: _LaunchStore, started: float, mapfile_path: Optional[str]) -> ImportResult:
        """
        Resultado de un lote que ya se había enviado. No lo reenvía.

        No hace un login propio: la primera consulta abre la sesión, y así una caída breve de DSpace
        se tolera igual que durante la espera.
        """
        launch = store.load()
        process_id = launch.process_id if launch else None
        if launch is None or process_id is None or launch.base_url != self._client.base_url:
            return ImportResult(
                "UNKNOWN",
                "La importación de este mismo lote ya se había enviado antes y no se repitió, para no duplicar "
                "ítems. Verificar en DSpace cómo terminó. Solo si no creó ningún ítem, borrar "
                f"'{store.path}' para poder importarlo de nuevo.",
                process_id,
            )
        logger.info("[DSpaceImport] El lote ya se había enviado: se espera el proceso %s.", process_id)
        return self._follow(process_id, started, mapfile_path=mapfile_path)

    def _follow(self, process_id: str, started: float, *, mapfile_path: Optional[str]) -> ImportResult:
        """Espera el proceso de una importación y arma el resultado. No lanza `ServiceError`."""
        try:
            process = self._wait(process_id, started)
        except ServiceError as exc:
            return _unconfirmed(process_id, exc)
        return self._result(process_id, process, started, mapfile_path=mapfile_path)

    def _wait(self, process_id: str, started: float) -> dict[str, Any]:
        timeout = min(_PROCESS_TIMEOUT, started + _WAIT_LIMIT - time.monotonic())
        return wait_for_process(self._client, process_id, timeout)

    def _result(
        self, process_id: str, process: dict[str, Any], started: float,
        *, wants_mapfile: bool = True, mapfile_path: Optional[str] = None,
    ) -> ImportResult:
        """Resultado de un proceso terminado, con sus archivos. No lanza `ServiceError`."""
        status = process.get("processStatus")
        wanted = [name for name, needed in (("mapfile", wants_mapfile), ("log", status == "FAILED")) if needed]
        files = self._download(process_id, wanted, started)
        mapfile = files.get("mapfile")
        if mapfile and mapfile_path:
            _save_mapfile(mapfile, mapfile_path, process_id)

        if status == "COMPLETED":
            if wants_mapfile and not mapfile:
                logger.warning(
                    "[DSpaceImport] La importación terminó bien, pero falta el mapfile. "
                    "Está en los archivos del proceso %s de DSpace.", process_id,
                )
            return ImportResult("COMPLETED", "Proceso completado", process_id, mapfile)
        if status == "FAILED":
            return ImportResult("FAILED", _log_excerpt(files.get("log")), process_id, mapfile)
        return ImportResult(
            "UNKNOWN", f"Estado final inesperado: {status}. Verificar en DSpace antes de reintentar.", process_id, mapfile,
        )

    def _download(self, process_id: str, wanted: list[str], started: float) -> dict[str, str]:
        """
        Descarga los archivos `wanted` del proceso. Lo que no se puede bajar falta en el resultado.

        El proceso ya terminó: una falla acá no cambia cómo terminó. Pasado `_DOWNLOAD_LIMIT` no se
        empieza ninguna descarga más.
        """
        contents: dict[str, str] = {}
        if not wanted:
            return contents
        try:
            _check_download_limit(started)
            files = self._client.process_files(process_id, timeout=_SHORT_TIMEOUT)
            for name in wanted:
                _check_download_limit(started)
                content = self._client.download_process_file(files, name, timeout=_SHORT_TIMEOUT)
                if content is not None:
                    contents[name] = content
        except ServiceError as exc:
            missing = ", ".join(name for name in wanted if name not in contents)
            logger.warning("[DSpaceImport] No se pudo bajar %s del proceso %s: %s", missing, process_id, exc)
        return contents


# ---------------------------------------------------------------------------
# Funciones sin registro de envío (también las usa el MCP)
# ---------------------------------------------------------------------------

def zip_saf(saf_dir: str) -> bytes:
    """Comprime el directorio SAF en memoria, con rutas relativas (`item_000/dublin_core.xml`)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for root, _, names in os.walk(saf_dir):
            for name in names:
                path = os.path.join(root, name)
                archive.write(path, os.path.relpath(path, saf_dir))
    return buffer.getvalue()


def wait_for_process(client: DSpaceClient, process_id: str, timeout: float) -> dict[str, Any]:
    """
    Espera a que el proceso termine, bien o mal, y lo devuelve. Consulta al menos una vez.

    Consultar no tiene efectos, así que tolera que DSpace no responda o falle hasta que venza el plazo.

    Raises:
        JobTimedOut: venció el plazo; `detail` es el último estado conocido. Si DSpace no respondió la
            última consulta, su causa (`__cause__`) es esa falla.
        ServiceError: otra falla (credenciales, proceso inexistente…), que esperar no resuelve.
    """
    deadline = time.monotonic() + timeout
    status = "RUNNING"
    failure: Optional[ServiceError] = None
    while True:
        try:
            process = client.get_process(process_id, timeout=_SHORT_TIMEOUT)
        except (ServiceUnavailable, ServiceFailed) as exc:
            if failure is None:  # un aviso por corte, no uno por consulta
                logger.warning("[DSpaceImport] DSpace no responde sobre el proceso %s; se sigue esperando: %s",
                               process_id, exc)
            failure = exc
        else:
            failure = None
            status = process.get("processStatus") or "RUNNING"
            if status not in _RUNNING_STATUSES:
                return process

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            message = f"El proceso {process_id} no terminó dentro de los {timeout:.0f} s (último estado: {status})."
            if failure is not None:
                message += f" DSpace no respondió la última consulta: {failure}"
            raise JobTimedOut(SERVICE, message, detail=status) from failure
        time.sleep(min(_POLL_INTERVAL, remaining))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _unconfirmed(process_id: str, exc: ServiceError) -> ImportResult:
    return ImportResult(
        "UNKNOWN",
        f"No se pudo confirmar cómo terminó el proceso {process_id} de DSpace. {exc} "
        "Verificar en DSpace antes de reintentar.",
        process_id,
    )


def _process_id(process: dict[str, Any]) -> Optional[str]:
    value = process.get("processId")
    return None if value in (None, "") else str(value)


def _check_download_limit(started: float) -> None:
    if time.monotonic() - started > _DOWNLOAD_LIMIT:
        raise JobTimedOut(SERVICE, "se agotó el tiempo de la operación")


def _write_durably(fh: Any, content: str) -> None:
    fh.write(content)
    fh.flush()
    os.fsync(fh.fileno())


def _save_mapfile(content: str, path: str, process_id: str) -> None:
    """Guarda el mapfile de forma atómica. Si no se puede, avisa: la importación ya terminó."""
    temp_path = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(temp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(temp_path, path)
    except OSError as exc:
        logger.warning(
            "[DSpaceImport] No se pudo guardar el mapfile en '%s': %s. Está en los archivos del proceso %s de DSpace.",
            path, exc, process_id,
        )


def _log_excerpt(log: Optional[str]) -> str:
    """Las últimas líneas del log de un proceso fallido."""
    if not log:
        return "El proceso falló y no se pudo obtener su log."
    return "\n".join(log.splitlines()[-_LOG_EXCERPT_LINES:])
