"""
Cliente HTTP para la API REST del servicio de Deduplicador.

Se comunica con los endpoints de /api/tool/deduplicator/ en el backend
(Backend-Modulo-Nacho).

Flujo de uso típico:
  1. detect_duplicates() autentica la sesión (lazy JWT) si aún no lo está.
  2. POST /api/tool/deduplicator/ para iniciar la deduplicación.
  3. Polling de GET /api/tool/deduplicator/jobs/{id}/ hasta que status == 'FINISHED'.
  4. Descarga del CSV resultado via GET /api/tool/deduplicator/jobs/{id}/results/.

Cuánto espera (el paso 3):
  El deduplicador compara todos contra todos: `len(csv1) × len(csv2)` pares en Python puro, y
  con el export de SEDICI en `csv1` un job puede durar de minutos a horas. Un timeout fijo no
  sirve (corta jobs sanos o cuelga uno muerto), así que se espera **mientras el job avance**:
  se falla si `progress` no cambia en `stall_timeout` segundos. `poll_timeout` queda como tope
  absoluto opcional (None = sin tope).

  `progress` es un DecimalField(5, 2) del backend: 10.000 pasos como máximo, así que con
  `csv1` de más de 10.000 filas un paso cubre varias filas. `stall_timeout` se calcula con los
  tamaños del job (`csv1_length`, `csv2_length`) para que siempre sea mucho mayor que lo que
  tarda un paso. No funciona con `multithread=True` (el backend deja `progress` en 0 hasta el
  final); el pipeline no lo usa.

  Un corte de red o un 502/503/504 al consultar el estado no aborta la espera: se sigue
  consultando y cuenta como falta de progreso. Así un reinicio del backend no pierde un job que
  sigue vivo; si el job murió con él, vence `stall_timeout`.

  Al abortar la espera (falta de progreso, tope absoluto o cancelación del nodo) se pide la
  cancelación del job (`PATCH`) como mejor esfuerzo. La excepción es un backend que no responde: el
  job puede seguir vivo, así que no se cancela y queda para retomarlo.

Reanudación (H7): con un `job_store`, el job queda registrado en disco apenas se envía y una segunda
llamada con las mismas entradas lo retoma (o solo descarga el resultado, si ya terminó) en lugar de
recalcularlo. El registro se borra cuando el job se cancela o ya no puede dar un resultado.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Callable, Optional

import httpx

from packages.bulk_import.clients.base_client import JwtRestClient, JwtRestClientError, read_file_bytes
from packages.bulk_import.clients.job_record import (
    JobRecord,
    JobRecordStore,
    download_error_discards_job,
    find_resumable_job,
    fingerprint_files,
)
from packages.bulk_import.errors.transient import TRANSIENT_HTTP_STATUSES

logger = logging.getLogger(__name__)

# Valores de estado que reporta el backend para los jobs de deduplicación
_STATUS_FINISHED  = "FINISHED"
_STATUS_FAILED    = "FAILED"
_STATUS_CANCELLED = "CANCELLED"

# Nombre del servicio en el registro de jobs
_SERVICE = "deduplicator"

# Cada cuánto se loguea el avance de un job largo
_LOG_EVERY_S = 60.0


# `max_length` de `description` en el backend: un valor más largo da `400` (`parse_description`)
DESCRIPTION_MAX_LENGTH = 255


def _description(source_name: str) -> str:
    """Descripción del job, recortada al largo que acepta el backend (un `source_name` largo daba `400`)."""
    return f"Deduplicación {source_name}"[:DESCRIPTION_MAX_LENGTH]


class DeduplicatorApiError(JwtRestClientError):
    """
    Excepción lanzada ante errores con la API de deduplicación.

    `job_cancelled` indica que el cliente abandonó el job y pidió su cancelación: no se puede retomar.
    """

    job_cancelled: bool = False


class DeduplicatorClient(JwtRestClient):
    """
    Cliente para el servicio de Deduplicador utilizando la API REST.

    Hereda de JwtRestClient el manejo de sesión y autenticación lazy.
    Solo implementa la lógica específica del dominio de deduplicación:
      - Envío de los dos CSVs al endpoint POST /api/tool/deduplicator/.
      - Polling por estado del job hasta FINISHED.
      - Descarga del CSV resultado.

    Attributes:
        base_url:      URL base del backend (ej. http://localhost:8000).
        poll_interval: Segundos entre cada intento de polling.
        poll_timeout:  Tiempo máximo de espera total en segundos.
    """

    # Modelo de costo para calcular `stall_timeout` (medido en relevamiento_backend_nacho.md §6)
    PROGRESS_STEPS = 10_000        # DecimalField(5, 2) del backend: 0,01 % de resolución
    ROW_OVERHEAD_S = 0.003         # consulta y guardado del job por cada fila de csv1
    PAIR_COST_S = 0.0005           # costo por par de documentos (hasta ~20 autores por documento)
    STALL_FLOOR_S = 120.0          # nunca menos que esto
    STALL_SAFETY = 10.0            # veces el tiempo estimado de un paso de `progress`

    def __init__(
        self,
        base_url: Optional[str] = None,
        poll_interval: float = 2.0,
        poll_timeout: Optional[float] = None,
        stall_timeout: Optional[float] = None,
    ) -> None:
        """
        Args:
            poll_timeout:  Tope absoluto de espera en segundos. None = sin tope.
            stall_timeout: Segundos sin cambios de `progress` que se toleran. None = se calcula
                           con los tamaños de los CSV (`estimate_stall_timeout`).
        """
        super().__init__(base_url=base_url, poll_interval=poll_interval)
        self.poll_timeout = poll_timeout  # type: ignore[assignment]  # None = sin tope
        self.stall_timeout = stall_timeout

    @classmethod
    def estimate_stall_timeout(cls, csv1_length: Optional[int], csv2_length: Optional[int]) -> float:
        """
        Segundos sin cambios de `progress` que se toleran para un job de esos tamaños.

        Un cambio visible de `progress` tarda `ceil(csv1 / 10.000)` filas de csv1, y cada fila
        cuesta `ROW_OVERHEAD_S + csv2 × PAIR_COST_S`. Se multiplica por `STALL_SAFETY` y nunca
        baja de `STALL_FLOOR_S`. Con las medidas actuales: csv1 = 10.000 y csv2 = 1.000 da un
        paso de ~0,5 s (se usan los 120 s); csv1 = 200.000 y csv2 = 1.000, ~10 s (120 s).
        """
        if not csv1_length or not csv2_length:
            return cls.STALL_FLOOR_S
        rows_per_step = max(1, math.ceil(csv1_length / cls.PROGRESS_STEPS))
        step_seconds = rows_per_step * (cls.ROW_OVERHEAD_S + csv2_length * cls.PAIR_COST_S)
        return max(cls.STALL_FLOOR_S, cls.STALL_SAFETY * step_seconds)

    @property
    def error_class(self) -> type[DeduplicatorApiError]:
        return DeduplicatorApiError

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    async def detect_duplicates(
        self,
        csv_file1_path: str,
        csv_file2_path: str,
        source_name: str,
        multithread: bool = False,
        on_progress: Optional[Callable[[float], None]] = None,
        job_store: Optional[JobRecordStore] = None,
    ) -> bytes:
        """
        Ejecuta el proceso completo de deduplicación y retorna el CSV de resultados en bytes.

        Args:
            csv_file1_path: Path al CSV de SEDICI en formato genérico.
            csv_file2_path: Path al CSV de origen en formato genérico.
            source_name:    Nombre del repositorio origen (para descripción del job).
            multithread:    Si el servidor debe usar procesamiento multihilo.
            on_progress:    Se llama con el `progress` (0-100) al empezar la espera y cada vez que
                            cambia. El nodo lo usa de heartbeat para el `idle_timeout` de LangGraph.
            job_store:      Dónde registrar el job para poder retomarlo. None = siempre se envía uno nuevo.

        Returns:
            Contenido del CSV de resultados de deduplicación como bytes.
        """
        await self._ensure_authenticated()
        if job_store is None:
            job_data = await self._start_job(csv_file1_path, csv_file2_path, source_name, multithread)
            await self._wait_for_job(
                job_data["id"],
                csv1_length=job_data.get("csv1_length"),
                csv2_length=job_data.get("csv2_length"),
                on_progress=on_progress,
            )
            return await self._download_results(job_data["id"])

        fingerprint = await asyncio.to_thread(fingerprint_files, (csv_file1_path, csv_file2_path))
        try:
            record = await find_resumable_job(
                job_store,
                service=_SERVICE,
                base_url=self.base_url,
                fingerprint=fingerprint,
                fetch_job=lambda job_id: self._session.get(self._job_url(job_id)),
                error_class=self.error_class,
            )
        except asyncio.CancelledError:
            await asyncio.shield(self._abandon_job(job_store))
            raise
        if record is None:
            job_data = await self._start_job(csv_file1_path, csv_file2_path, source_name, multithread)
            record = JobRecord(
                service=_SERVICE,
                base_url=self.base_url,
                job_id=job_data["id"],
                fingerprint=fingerprint,
                creation_date=job_data.get("creation_date"),
                csv1_length=job_data.get("csv1_length"),
                csv2_length=job_data.get("csv2_length"),
            )
            try:
                await asyncio.to_thread(job_store.save, record)
            except asyncio.CancelledError:
                await asyncio.shield(self._abandon_job(job_store, record))
                raise
        return await self._download_recorded(record, job_store, on_progress)

    # ------------------------------------------------------------------
    # Métodos internos
    # ------------------------------------------------------------------

    def _job_url(self, job_id: int) -> str:
        return self._url(f"/api/tool/deduplicator/jobs/{job_id}/")

    async def _start_job(
        self, csv1_path: str, csv2_path: str, source_name: str, multithread: bool,
    ) -> dict:
        """Envía el job y registra en el log su id y sus tamaños."""
        job_data = await self._post_job(csv1_path, csv2_path, source_name, multithread)
        logger.info(
            "[DeduplicatorClient] Job de deduplicación %s iniciado (csv1=%s filas, csv2=%s filas).",
            job_data["id"], job_data.get("csv1_length"), job_data.get("csv2_length"),
        )
        return job_data

    async def _abandon_job(self, job_store: JobRecordStore, record: Optional[JobRecord] = None) -> None:
        """Cancela el job registrado y lo olvida: se canceló el run antes de empezar a esperarlo."""
        record = record or await asyncio.to_thread(job_store.load)
        if record is not None:
            await self._cancel_job(record.job_id)
            await asyncio.to_thread(job_store.clear)

    async def _download_recorded(
        self,
        record: JobRecord,
        job_store: JobRecordStore,
        on_progress: Optional[Callable[[float], None]],
    ) -> bytes:
        """Espera y descarga un job registrado, y descarta el registro si el job ya no sirve."""
        try:
            await self._wait_for_job(
                record.job_id,
                csv1_length=record.csv1_length,
                csv2_length=record.csv2_length,
                on_progress=on_progress,
            )
        except asyncio.CancelledError:
            # `_wait_for_job` ya pidió la cancelación del job
            await asyncio.shield(asyncio.to_thread(job_store.clear))
            raise
        except DeduplicatorApiError as exc:
            if exc.job_cancelled:
                await asyncio.to_thread(job_store.clear)
            raise

        try:
            return await self._download_results(record.job_id)
        except DeduplicatorApiError as exc:
            if download_error_discards_job(exc.http_status):
                await asyncio.to_thread(job_store.clear)
            raise

    async def _submit_job(
        self,
        csv1_path: str,
        csv2_path: str,
        source_name: str,
        multithread: bool,
    ) -> int:
        """Sube los dos CSVs al endpoint POST /api/tool/deduplicator/ y devuelve el id del job."""
        return (await self._post_job(csv1_path, csv2_path, source_name, multithread))["id"]

    async def _post_job(
        self,
        csv1_path: str,
        csv2_path: str,
        source_name: str,
        multithread: bool,
    ) -> dict:
        """POST /api/tool/deduplicator/: devuelve el job serializado (con `csv1_length` y `csv2_length`)."""
        url = self._url("/api/tool/deduplicator/")

        # Los archivos se leen en un hilo: httpx leería un file object dentro del event loop
        csv1_bytes = await asyncio.to_thread(read_file_bytes, csv1_path)
        csv2_bytes = await asyncio.to_thread(read_file_bytes, csv2_path)
        files = {
            "csv_file1": (csv1_path.split("/")[-1], csv1_bytes, "text/csv"),
            "csv_file2": (csv2_path.split("/")[-1], csv2_bytes, "text/csv"),
        }
        data = {
            "description": json.dumps(_description(source_name)),
            "multithread": "true" if multithread else "false",
        }
        response = await self._session.post(url, files=files, data=data)

        if not response.is_success:
            raise DeduplicatorApiError(
                f"Error al enviar deduplicación: {response.status_code} — {response.text}",
                http_status=response.status_code,
                detail=response.text,
            )

        job_data = response.json()
        if not job_data.get("id"):
            raise DeduplicatorApiError("No se obtuvo el ID del job de deduplicación.", invalid_response=True)

        return job_data

    async def _wait_for_job(
        self,
        job_id: int,
        csv1_length: Optional[int] = None,
        csv2_length: Optional[int] = None,
        on_progress: Optional[Callable[[float], None]] = None,
    ) -> None:
        """
        Hace polling sobre el estado del job hasta que termine (FINISHED/FAILED/CANCELLED).

        Se espera mientras `progress` cambie. Falla si pasan `stall_timeout` segundos sin
        cambios o si se supera el tope absoluto `poll_timeout` (si hay uno); en ambos casos
        `timed_out=True` y, si el backend responde, se pide la cancelación del job
        (`job_cancelled=True`). Si la última consulta no tuvo respuesta no se cancela: el job puede
        seguir vivo. Si la tarea se cancela (por ejemplo, el `idle_timeout` del nodo), también se
        pide la cancelación antes de propagar.

        Raises:
            DeduplicatorApiError: Si el job falla, fue cancelado, o se supera el timeout.
        """
        status_url = self._job_url(job_id)
        stall_timeout = self.stall_timeout or self.estimate_stall_timeout(csv1_length, csv2_length)
        started = time.monotonic()
        deadline = None if self.poll_timeout is None else started + self.poll_timeout
        last_progress: Optional[float] = None
        last_change = started
        last_log = started
        backend_responds = True

        if on_progress:
            on_progress(0.0)

        try:
            while deadline is None or time.monotonic() < deadline:
                await asyncio.sleep(
                    self.poll_interval if deadline is None else self._poll_sleep(deadline)
                )

                try:
                    response = await self._session.get(status_url)
                except httpx.TransportError as exc:
                    # Un corte de red o un reinicio del backend no tiene por qué perder un job de horas:
                    # se sigue consultando y, si el job no reaparece avanzando, vence `stall_timeout`
                    backend_responds = False
                    logger.warning("[DeduplicatorClient] Job %s: no se pudo consultar el estado (%s).", job_id, exc)
                    if time.monotonic() - last_change > stall_timeout:
                        raise DeduplicatorApiError(
                            f"El job de deduplicación {job_id} no avanzó en {stall_timeout:.0f}s "
                            f"(el backend no respondió: {exc}).",
                            job_id=job_id,
                            timed_out=True,
                        ) from exc
                    continue
                backend_responds = response.is_success or response.status_code not in TRANSIENT_HTTP_STATUSES
                if not backend_responds:
                    logger.warning("[DeduplicatorClient] Job %s: el backend respondió %s al consultar el estado.", job_id, response.status_code)
                    if time.monotonic() - last_change > stall_timeout:
                        raise DeduplicatorApiError(
                            f"El job de deduplicación {job_id} no avanzó en {stall_timeout:.0f}s "
                            f"(el backend respondió {response.status_code}).",
                            job_id=job_id,
                            http_status=response.status_code,
                            timed_out=True,
                        )
                    continue
                if not response.is_success:
                    raise DeduplicatorApiError(
                        f"Error al consultar estado del job {job_id}: "
                        f"{response.status_code} — {response.text}",
                        http_status=response.status_code,
                        job_id=job_id,
                        detail=response.text,
                    )

                job_data = response.json()
                status = job_data.get("status", "IN_PROGRESS")
                progress = float(job_data.get("progress", 0))
                now = time.monotonic()

                logger.debug(
                    "[DeduplicatorClient] Job %s — status=%s, progress=%.2f%%",
                    job_id, status, progress,
                )

                if status == _STATUS_FINISHED:
                    return

                if status == _STATUS_FAILED:
                    raise DeduplicatorApiError(
                        f"El proceso de deduplicación {job_id} falló en el servidor: "
                        f"{job_data.get('observations')}",
                        job_id=job_id,
                        detail=str(job_data.get("observations")),
                    )

                if status == _STATUS_CANCELLED:
                    raise DeduplicatorApiError(
                        f"El proceso de deduplicación {job_id} fue cancelado.",
                        job_id=job_id,
                    )

                if progress != last_progress:
                    last_progress = progress
                    last_change = now
                    if on_progress:
                        on_progress(progress)
                elif now - last_change > stall_timeout:
                    raise DeduplicatorApiError(
                        f"El job de deduplicación {job_id} no avanzó en {stall_timeout:.0f}s "
                        f"(progress={progress:.2f}%).",
                        job_id=job_id,
                        timed_out=True,
                    )

                if now - last_log >= _LOG_EVERY_S:
                    last_log = now
                    logger.info(
                        "[DeduplicatorClient] Job %s: %.2f%% en %.0fs%s",
                        job_id, progress, now - started, self._eta_text(progress, now - started),
                    )

            raise DeduplicatorApiError(
                f"Timeout de espera del job {job_id} ({self.poll_timeout}s).",
                job_id=job_id,
                timed_out=True,
            )
        except asyncio.CancelledError:
            # Lo cancelaron desde afuera (idle_timeout del nodo, cancelación del run): el job no
            # tiene por qué seguir consumiendo CPU en el backend
            await asyncio.shield(self._cancel_job(job_id))
            raise
        except DeduplicatorApiError as exc:
            if exc.timed_out and backend_responds:
                await self._cancel_job(job_id)
                exc.job_cancelled = True
            raise

    @staticmethod
    def _eta_text(progress: float, elapsed: float) -> str:
        """Tiempo restante estimado por extrapolación lineal (`progress` es lineal en las filas de csv1)."""
        if progress < 0.5:
            return ""
        remaining = elapsed * (100.0 - progress) / progress
        return f", faltan ~{remaining / 60:.0f} min"

    async def _cancel_job(self, job_id: int) -> None:
        """
        Pide la cancelación del job (`PATCH /jobs/{id}/`). Mejor esfuerzo: nunca lanza.
        """
        try:
            response = await self._session.patch(
                self._job_url(job_id), timeout=httpx.Timeout(5.0),
            )
            logger.warning("[DeduplicatorClient] Se pidió cancelar el job %s (HTTP %s).", job_id, response.status_code)
        except Exception as exc:  # noqa: BLE001 - la cancelación nunca debe tapar el error original
            logger.warning("[DeduplicatorClient] No se pudo cancelar el job %s: %s", job_id, exc)

    async def _download_results(self, job_id: int) -> bytes:
        """Descarga el CSV de resultados del job finalizado."""
        logger.info("[DeduplicatorClient] Job %s completado. Descargando resultados.", job_id)
        url = self._url(f"/api/tool/deduplicator/jobs/{job_id}/results/")
        response = await self._session.get(url)

        if not response.is_success:
            raise DeduplicatorApiError(
                f"Error al descargar resultados: {response.status_code} — {response.text}",
                http_status=response.status_code,
                job_id=job_id,
                detail=response.text,
            )

        return response.content
