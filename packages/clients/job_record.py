"""
Registro en disco de los jobs asíncronos del backend, para retomarlos en lugar de reenviarlos (H7).

LangGraph puede correr un nodo más de una vez (reintento de la `RetryPolicy`, "reintentar más tarde"
del operador, reanudación después de una caída) y descarta lo que devuelve un nodo que falla. Por eso
el `job_id` no puede guardarse en el `State`: se escribe en un archivo junto al CSV de salida del nodo
(`dedup.csv` → `dedup.csv.job.json`) apenas el backend acepta el job.

Al volver a correr, `find_resumable_job` decide si ese job todavía sirve:

  - `fingerprint` (hash de los archivos enviados): si cambió una entrada, el job es viejo.
  - `creation_date`: si se recreó la base del backend, el mismo id puede ser de otro job.

Límite conocido: si el `POST` llega al backend pero se pierde la respuesta, no hay id que guardar y el
reintento crea un segundo job. Evitarlo requiere una clave de idempotencia en el backend.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import Any, Awaitable, Callable, Optional, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from packages.clients.errors import AuthRejected, ServiceError, ServiceNotConfigured, ServiceUnavailable
from packages.clients.http import error_for_response

logger = logging.getLogger(__name__)

_SUFFIX = ".job.json"
_CHUNK_SIZE = 1024 * 1024
_HTTP_NOT_FOUND = 404
# Con estos estados el job ya no puede dar un resultado: hay que enviar uno nuevo
_DEAD_STATUSES = frozenset({"FAILED", "CANCELLED"})
# Fallas que no dicen nada sobre el job: el servicio no responde, o el problema es la sesión
_KEEPS_JOB: tuple[type[ServiceError], ...] = (ServiceUnavailable, AuthRejected, ServiceNotConfigured)


class JobRecord(BaseModel):
    """Job enviado al backend, con lo necesario para reconocerlo y retomarlo."""

    model_config = ConfigDict(frozen=True)

    service: str
    base_url: str
    job_id: int
    fingerprint: str
    creation_date: Optional[str] = None
    csv1_length: Optional[int] = None
    csv2_length: Optional[int] = None
    timed_out_once: bool = False


class JobRecordStore:
    """
    Lee y escribe el `JobRecord` de un nodo. Los métodos son síncronos: se llaman con `asyncio.to_thread`.

    El registro es una optimización: si no se puede leer o escribir se avisa en el log y el nodo sigue
    (a lo sumo, un reintento vuelve a enviar el job).
    """

    def __init__(self, path: str) -> None:
        self.path = path

    @classmethod
    def for_output(cls, output_path: str) -> "JobRecordStore":
        """Registro del job que produce `output_path`."""
        return cls(output_path + _SUFFIX)

    def load(self) -> Optional[JobRecord]:
        """Devuelve el registro, o None si no existe o no se puede interpretar."""
        try:
            with open(self.path, encoding="utf-8") as fh:
                return JobRecord.model_validate_json(fh.read())
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, ValidationError) as exc:
            logger.warning("[JobRecord] Se ignora el registro ilegible '%s': %s", self.path, exc)
            return None

    def save(self, record: JobRecord) -> None:
        """Escribe el registro de forma atómica: nunca queda un archivo a medias."""
        temp_path = f"{self.path}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(temp_path, "w", encoding="utf-8") as fh:
                fh.write(record.model_dump_json(indent=2))
            os.replace(temp_path, self.path)
        except OSError as exc:
            logger.warning("[JobRecord] No se pudo guardar el job %s en '%s': %s", record.job_id, self.path, exc)

    def clear(self) -> None:
        """Borra el registro: la próxima ejecución envía un job nuevo."""
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("[JobRecord] No se pudo borrar '%s': %s", self.path, exc)


def fingerprint_files(paths: Sequence[str]) -> str:
    """Hash del contenido de los archivos, en orden: cambia si cambia un byte o si se intercambian."""
    combined = hashlib.sha256()
    for path in paths:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while chunk := fh.read(_CHUNK_SIZE):
                digest.update(chunk)
        combined.update(digest.digest())
    return combined.hexdigest()


def download_error_discards_job(exc: ServiceError) -> bool:
    """
    True si el error al descargar el resultado de un job `FINISHED` indica que el job ya no sirve.

    Un servicio que no responde o un problema de credenciales no dice nada sobre el job. Cualquier
    otro error (archivo borrado, conflicto, error interno) se repetiría en cada reintento si el
    registro se conservara.
    """
    return not isinstance(exc, _KEEPS_JOB)


async def find_resumable_job(
    store: JobRecordStore,
    *,
    service: str,
    base_url: str,
    fingerprint: str,
    fetch_job: Callable[[int], Awaitable[httpx.Response]],
) -> Optional[JobRecord]:
    """
    Job registrado que se puede retomar (en curso o terminado), o None si hay que enviar uno nuevo.

    Borra el registro si el job ya no sirve. Si el backend no puede contestar (corte de red, `503`,
    credenciales) lo conserva y propaga el error: enviar otro job sería justo lo que se quiere evitar.

    Args:
        service:   servicio del job (`ServiceError.service` y `JobRecord.service`).
        fetch_job: consulta el estado de un job por id (`GET /jobs/{id}/`), con los errores de red
            ya traducidos a `ServiceUnavailable`.

    Raises:
        ServiceUnavailable: si no se puede conectar con el backend.
        ServiceError: la excepción de `error_for_response` si el backend responde un error distinto de `404`.
    """
    record = await asyncio.to_thread(store.load)
    if record is None:
        return None
    if (record.service, record.base_url, record.fingerprint) != (service, base_url, fingerprint):
        return await _discard(store, record, "cambiaron las entradas o el backend")

    response = await fetch_job(record.job_id)
    if response.status_code == _HTTP_NOT_FOUND:
        return await _discard(store, record, "el backend ya no lo tiene")
    if not response.is_success:
        raise error_for_response(
            service, response, f"Error al consultar el job {record.job_id} de {service} que se iba a retomar",
            job_id=record.job_id,
        )

    job: dict[str, Any] = response.json()
    if job.get("status") in _DEAD_STATUSES:
        return await _discard(store, record, f"terminó en {job['status']}")
    if record.creation_date and job.get("creation_date") != record.creation_date:
        return await _discard(store, record, "ese id ahora es de otro job")

    logger.info(
        "[JobRecord] Se retoma el job %s de %s (%s): no se reenvía.", record.job_id, service, job.get("status"),
    )
    return record


async def _discard(store: JobRecordStore, record: JobRecord, reason: str) -> None:
    logger.info("[JobRecord] El job %s de %s no se retoma: %s.", record.job_id, record.service, reason)
    await asyncio.to_thread(store.clear)
