"""
Cliente HTTP para la API REST del servicio de Crosswalk.

Encapsula las llamadas a los endpoints de /api/tool/crosswalk/ del
backend (Backend-Modulo-Nacho).

Flujo de uso típico:
  1. run_crosswalk() autentica la sesión (lazy JWT) si aún no lo está.
  2. Sube el CSV + config como multipart/form-data.
  3. La API inicia el job y lo procesa en un thread (asíncrono).
  4. Se hace polling de GET /api/tool/crosswalk/jobs/{id}/ hasta status == FINISHED
     (o FAILED, con sus `observations`) y recién entonces se descarga
     GET /api/tool/crosswalk/jobs/{id}/resources/?resource=results.
     No se puede descargar antes: el backend sirve el archivo mientras lo escribe.

Reanudación (H7): con un `job_store`, el job queda registrado en disco apenas se envía y una segunda
llamada con las mismas entradas lo retoma en lugar de reenviarlo. Si vence `poll_timeout`, el job se
conserva una vez (puede estar por terminar); si vence de nuevo al retomarlo, se cancela y se descarta.

Errores: las fallas llegan como excepciones de `packages.clients.errors` (`ServiceUnavailable`,
`JobTimedOut`, `ServiceFailed`…). La URL y las credenciales se pasan al crear el cliente; el
pipeline los crea con `packages.bulk_import.clients.backend.crosswalk_client`.

`CrosswalkRunner` ejecuta un crosswalk de punta a punta (envío, espera, descarga y escritura del
resultado) con el registro del job junto al archivo de salida.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Callable, Optional

import httpx

from packages.clients.errors import JobTimedOut, ProtocolMismatch, ServiceError, ServiceFailed
from packages.clients.jwt_rest import JwtRestClient, read_file_bytes
from packages.clients.job_record import (
    JobRecord,
    JobRecordStore,
    download_error_discards_job,
    find_resumable_job,
    fingerprint_files,
)

logger = logging.getLogger(__name__)

# Valores de estado que reporta el backend para los jobs de crosswalk
_STATUS_FINISHED  = "FINISHED"
_STATUS_FAILED    = "FAILED"
_STATUS_CANCELLED = "CANCELLED"



class CrosswalkClient(JwtRestClient):
    """
    Cliente para el servicio REST de Crosswalk con autenticación JWT.

    Hereda de JwtRestClient el manejo de sesión y autenticación lazy.
    Solo implementa la lógica específica del dominio de crosswalk:
      - Envío del CSV + config al endpoint POST /api/tool/crosswalk/.
      - Polling por existencia del archivo resultado.
      - Descarga del CSV resultante.

    Attributes:
        base_url:      URL base del backend (ej. http://localhost:8000).
        poll_interval: Segundos entre cada intento de descarga del resultado.
        poll_timeout:  Tiempo máximo de espera total en segundos.
    """

    service = "crosswalk"
    label = "el servicio de crosswalk"

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    async def run_crosswalk(
        self,
        csv_path: str,
        config_path: str,
        description: Optional[dict] = None,
        job_store: Optional[JobRecordStore] = None,
    ) -> bytes:
        """
        Ejecuta un job de crosswalk completo y devuelve el CSV resultante.

        Autentica la sesión si todavía no lo está (lazy auth), sube el CSV
        y el config JSON al backend, espera a que el job termine
        y descarga el archivo resultado.

        Args:
            csv_path:    Path al CSV fuente a transformar.
            config_path: Path al JSON de crosswalk config.
            description: Diccionario opcional de descripción del job.
            job_store:   Dónde registrar el job para poder retomarlo. None = siempre se envía uno nuevo.

        Returns:
            Contenido del CSV transformado como bytes.

        Raises:
            ServiceError: si el servicio falla (ver `packages/clients/http.py`), el job termina
                `FAILED` o `CANCELLED` (`ServiceFailed`) o no termina en `poll_timeout` (`JobTimedOut`).
            FileNotFoundError: Si alguno de los archivos no existe.
        """
        await self._ensure_authenticated()
        if job_store is None:
            job_id = await self._submit_job(csv_path, config_path, description or {})
            return await self._download_result(job_id)

        fingerprint = await asyncio.to_thread(fingerprint_files, (csv_path, config_path))
        record = await find_resumable_job(
            job_store,
            service=self.service,
            base_url=self.base_url,
            fingerprint=fingerprint,
            fetch_job=self._fetch_job,
        )
        if record is None:
            job_data = await self._post_job(csv_path, config_path, description or {})
            record = JobRecord(
                service=self.service,
                base_url=self.base_url,
                job_id=job_data["id"],
                fingerprint=fingerprint,
                creation_date=job_data.get("creation_date"),
            )
            await asyncio.to_thread(job_store.save, record)
        return await self._download_recorded(record, job_store)

    # ------------------------------------------------------------------
    # Métodos internos
    # ------------------------------------------------------------------

    def _job_url(self, job_id: int) -> str:
        return self._url(f"/api/tool/crosswalk/jobs/{job_id}/")

    async def _fetch_job(self, job_id: int) -> httpx.Response:
        """`GET /jobs/{id}/`, con los errores de red traducidos."""
        url = self._job_url(job_id)
        with self._network_errors():
            return await self._session.get(url)

    async def _download_recorded(self, record: JobRecord, job_store: JobRecordStore) -> bytes:
        """Espera y descarga un job registrado, y descarta el registro si el job ya no sirve."""
        try:
            await self._wait_for_job(record.job_id)
        except JobTimedOut:
            if record.timed_out_once:
                # Ya se le dio una segunda oportunidad: reintentar de nuevo esperaría un job muerto
                await self._cancel_job(record.job_id)
                await asyncio.to_thread(job_store.clear)
            else:
                await asyncio.to_thread(job_store.save, record.model_copy(update={"timed_out_once": True}))
            raise

        try:
            return await self._fetch_result(record.job_id)
        except ServiceError as exc:
            if download_error_discards_job(exc):
                await asyncio.to_thread(job_store.clear)
            raise

    async def _cancel_job(self, job_id: int) -> None:
        """Pide la cancelación del job (`PATCH /jobs/{id}/`). Mejor esfuerzo: nunca lanza."""
        try:
            response = await self._session.patch(self._job_url(job_id), timeout=httpx.Timeout(5.0))
            logger.warning("[CrosswalkClient] Se pidió cancelar el job %s (HTTP %s).", job_id, response.status_code)
        except Exception as exc:  # noqa: BLE001 - la cancelación nunca debe tapar el error original
            logger.warning("[CrosswalkClient] No se pudo cancelar el job %s: %s", job_id, exc)

    async def _submit_job(self, csv_path: str, config_path: str, description: dict) -> int:
        """Sube el CSV y el config, y devuelve el id del job creado."""
        return (await self._post_job(csv_path, config_path, description))["id"]

    async def _post_job(self, csv_path: str, config_path: str, description: dict) -> dict:
        """
        Sube el CSV y el config al endpoint POST /api/tool/crosswalk/.

        Returns:
            El CrosswalkJob creado, serializado (con `id` y `creation_date`).

        Raises:
            ServiceError: si el servidor responde con un error o sin el `id` del job.
        """
        url = self._url("/api/tool/crosswalk/")

        # Los archivos se leen en un hilo: httpx leería un file object dentro del event loop
        csv_bytes = await asyncio.to_thread(read_file_bytes, csv_path)
        config_bytes = await asyncio.to_thread(read_file_bytes, config_path)
        files = {
            "csv":    (csv_path.split("/")[-1],    csv_bytes,    "text/csv"),
            "config": (config_path.split("/")[-1], config_bytes, "application/json"),
        }
        data = {"description": json.dumps(description)}

        logger.debug("[CrosswalkClient] POST %s", url)
        with self._network_errors():
            response = await self._session.post(url, files=files, data=data)

        if not response.is_success:
            raise self._response_error(response, "Error al enviar el job de crosswalk")

        job_data = response.json()
        if not job_data.get("id"):
            raise ProtocolMismatch(
                self.service, f"La respuesta del servicio de crosswalk no contiene 'id': {job_data}",
                detail=response.text,
            )

        return job_data

    async def _download_result(self, job_id: int) -> bytes:
        """
        Espera a que el job termine y descarga el CSV resultado.

        El backend sirve `result.csv` apenas existe, **aunque el job siga `IN_PROGRESS` y el
        archivo esté incompleto** (con 20.000 filas, el primer `200` llegó con 1.002 líneas de
        20.001). Por eso no se descarga hasta que `GET /jobs/{id}/` informa `FINISHED`.
        """
        await self._wait_for_job(job_id)
        return await self._fetch_result(job_id)

    async def _fetch_result(self, job_id: int) -> bytes:
        """Descarga el CSV de un job `FINISHED`."""
        url = self._url(f"/api/tool/crosswalk/jobs/{job_id}/resources/")
        with self._network_errors():
            response = await self._session.get(url, params={"resource": "results"})
        if response.status_code != 200:
            raise self._response_error(response, f"Error al descargar el resultado del crosswalk {job_id}", job_id)
        return response.content

    async def _wait_for_job(self, job_id: int) -> None:
        """
        Hace polling sobre `GET /api/tool/crosswalk/jobs/{id}/` hasta que termine.

        El `progress` del crosswalk solo vale 0 o 100: no sirve para detectar un job colgado, así
        que el límite es un deadline de tiempo real (`poll_timeout`).

        Raises:
            ServiceFailed: si el job falla (con sus `observations`) o fue cancelado.
            JobTimedOut: si se supera `poll_timeout`.
            ServiceError: si el status HTTP de la consulta no es un éxito.
        """
        status_url = self._job_url(job_id)
        started = time.monotonic()
        deadline = started + self.poll_timeout

        while time.monotonic() < deadline:
            await asyncio.sleep(self._poll_sleep(deadline))

            with self._network_errors():
                response = await self._session.get(status_url)
            if not response.is_success:
                raise self._response_error(response, f"Error al consultar el estado del crosswalk {job_id}", job_id)

            job_data = response.json()
            status = job_data.get("status", "IN_PROGRESS")

            if status == _STATUS_FINISHED:
                logger.info(
                    "[CrosswalkClient] Job %d completado (%.1fs). Descargando resultado.",
                    job_id, time.monotonic() - started,
                )
                return

            if status == _STATUS_FAILED:
                raise ServiceFailed(
                    self.service,
                    f"El crosswalk {job_id} falló en el servidor: {job_data.get('observations')}",
                    job_id=job_id,
                    detail=str(job_data.get("observations")),
                )

            if status == _STATUS_CANCELLED:
                raise ServiceFailed(self.service, f"El crosswalk {job_id} fue cancelado.", job_id=job_id)

        raise JobTimedOut(
            self.service, f"El crosswalk {job_id} no terminó en {self.poll_timeout}s.", job_id=job_id,
        )


class CrosswalkRunner:
    """
    Ejecuta un crosswalk de punta a punta y escribe el resultado en disco.

    No tiene estado: recibe la fábrica de clientes (`client_factory`), así quien lo usa decide de
    dónde salen la URL y las credenciales. El pipeline le pasa
    `packages.bulk_import.clients.backend.crosswalk_client`.
    """

    def __init__(self, client_factory: Callable[[], CrosswalkClient]) -> None:
        self._client_factory = client_factory

    async def run(self, csv_input_path: str, config_json_path: str, csv_output_path: str) -> str:
        """
        Aplica el crosswalk de `config_json_path` al CSV de entrada y guarda el resultado en
        `csv_output_path`.

        El job queda registrado junto a `csv_output_path`: si se vuelve a correr con las mismas
        entradas, lo retoma en lugar de reenviarlo (H7).

        Returns:
            Mensaje de éxito con la ruta del archivo guardado.

        Raises:
            ServiceError: si el servicio falla (sin envolver: quien lo usa la traduce por tipo).
        """
        client = self._client_factory()
        try:
            result_bytes = await client.run_crosswalk(
                csv_path=csv_input_path,
                config_path=config_json_path,
                job_store=JobRecordStore.for_output(csv_output_path),
            )
        finally:
            await client.aclose()
        await asyncio.to_thread(self._write_output, result_bytes, csv_output_path)
        return f"Éxito: Mapeo realizado correctamente. Archivo guardado en '{csv_output_path}'"

    @staticmethod
    def _write_output(content: bytes, output_path: str) -> None:
        """Escribe los bytes del resultado en el path de salida."""
        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        with open(output_path, "wb") as fh:
            fh.write(content)
