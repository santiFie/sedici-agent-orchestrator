"""
Cliente HTTP base con autenticación JWT lazy y polling genérico.

Define la clase `JwtRestClient` como Template Method para los servicios
REST del backend (Crosswalk, Deduplicador). Elimina la duplicación de:
  - Manejo de sesión HTTP con `httpx.AsyncClient`
  - Autenticación lazy via JWT (POST /api/auth/login/)
  - Lógica de polling hasta completar un job

Los clientes son async: los nodos que los usan corren en el event loop y
pueden llevar un `TimeoutPolicy`. Cada request tiene un timeout de conexión y
de lectura (H5); el polling espera con `asyncio.sleep`. La sesión HTTP se cierra
con `aclose()` o usando el cliente como `async with`.

Los clientes concretos solo implementan los métodos específicos de su dominio.
"""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from typing import Callable, Optional

import httpx

from packages.bulk_import.utils.config import config

logger = logging.getLogger(__name__)


def read_file_bytes(path: str) -> bytes:
    """Lee un archivo completo (síncrono: se llama con `asyncio.to_thread`)."""
    with open(path, "rb") as fh:
        return fh.read()

# Timeout por request: la conexión falla rápido; la lectura y la escritura
# (subida de CSVs) tienen margen. El tiempo total del job lo acota `poll_timeout`.
DEFAULT_HTTP_TIMEOUT = httpx.Timeout(60.0, connect=5.0)


class JwtRestClientError(Exception):
    """
    Excepción base para errores de los clientes REST JWT.

    Además del mensaje, lleva datos estructurados opcionales para el `context`
    del `ErrorContract` (D25): el status HTTP, el id del job y el texto crudo
    del servicio. El mensaje (`str(exc)`) no cambia.

    `timed_out` marca el timeout de negocio: el servicio responde, pero el job
    no terminó dentro de `poll_timeout`. No es un error de datos ni de red, y
    los clasificadores lo llevan a su code `*_JOB_TIMEOUT` (H5).

    Dos flags más para causas que no tienen `http_status` (H6, D6), así los
    clasificadores no leen el texto del mensaje:
      - `missing_credentials`: faltan las credenciales en la configuración; no se
        llegó a llamar al servicio.
      - `invalid_response`: el servicio respondió 2XX, pero sin un campo que el
        cliente necesita (`access` del login, `id` del job).
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: Optional[int] = None,
        job_id: Optional[int] = None,
        detail: Optional[str] = None,
        timed_out: bool = False,
        missing_credentials: bool = False,
        invalid_response: bool = False,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.job_id = job_id
        self.detail = detail
        self.timed_out = timed_out
        self.missing_credentials = missing_credentials
        self.invalid_response = invalid_response


class JwtRestClient(ABC):
    """
    Cliente HTTP base con autenticación JWT lazy y soporte de polling.

    Template Method para el flujo común de los servicios REST del backend:
      1. Autenticación lazy: el token JWT se obtiene en el primer request real.
      2. Submit: sube archivos y datos via multipart/form-data.
      3. Polling: espera a que el job del servidor termine.
      4. Download: descarga el resultado del job.

    Las subclases concretan el endpoint de login, las URLs de los jobs y
    la lógica de verificación de completitud.

    Attributes:
        base_url:      URL base del backend (ej. http://localhost:8000).
        poll_interval: Segundos entre cada intento de polling.
        poll_timeout:  Tiempo máximo de espera total en segundos.
        http_timeout:  Timeout de cada request (conexión, lectura, escritura).
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        poll_interval: float = 2.0,
        poll_timeout: float = 300.0,
        http_timeout: httpx.Timeout = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self.base_url = (base_url or self._default_base_url()).rstrip("/")
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._session = httpx.AsyncClient(timeout=http_timeout)
        self._authenticated = False

    async def aclose(self) -> None:
        """Cierra la sesión HTTP y sus conexiones."""
        await self._session.aclose()

    async def __aenter__(self) -> "JwtRestClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Métodos abstractos: las subclases definen el dominio específico
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def error_class(self) -> type[JwtRestClientError]:
        """Clase de excepción específica del dominio del cliente."""
        ...

    @property
    def login_endpoint(self) -> str:
        """Endpoint de autenticación JWT. Sobrescribible si difiere."""
        return "/api/auth/login/"

    def _default_base_url(self) -> str:
        """URL base tomada de CROSSWALK_API_URL (sin valor por defecto)."""
        return (getattr(config, "CROSSWALK_API_URL", "") or "").rstrip("/")

    # ------------------------------------------------------------------
    # API pública: autenticación
    # ------------------------------------------------------------------

    async def login(self) -> None:
        """
        Obtiene tokens JWT y los inyecta en la sesión HTTP.

        Lee las credenciales desde el objeto `config` del proyecto:
          - CROSSWALK_API_USERNAME
          - CROSSWALK_API_PASSWORD

        Raises:
            JwtRestClientError: Si las credenciales están ausentes o son inválidas.
        """
        username = getattr(config, "CROSSWALK_API_USERNAME", None)
        password = getattr(config, "CROSSWALK_API_PASSWORD", None)

        if not username or not password:
            raise self.error_class(
                "Credenciales no configuradas. Definí CROSSWALK_API_USERNAME y "
                "CROSSWALK_API_PASSWORD en el archivo .env o en la configuración.",
                missing_credentials=True,
            )

        url = self._url(self.login_endpoint)
        logger.debug("[%s] Autenticando con usuario '%s'", self.__class__.__name__, username)

        response = await self._session.post(url, json={"username": username, "password": password})

        if not response.is_success:
            raise self.error_class(
                f"Error de autenticación: {response.status_code} — {response.text}",
                http_status=response.status_code,
            )

        access_token = response.json().get("access")
        if not access_token:
            raise self.error_class(
                "La respuesta de login no contiene 'access'.",
                invalid_response=True,
                detail=response.text,
            )

        self._session.headers.update({"Authorization": f"Bearer {access_token}"})
        self._authenticated = True
        logger.info("[%s] Autenticación exitosa.", self.__class__.__name__)

    async def _ensure_authenticated(self) -> None:
        """Autentica si todavía no se ha hecho (lazy auth)."""
        if not self._authenticated:
            await self.login()

    # ------------------------------------------------------------------
    # Métodos auxiliares protegidos
    # ------------------------------------------------------------------

    def _url(self, path: str) -> str:
        """
        Construye la URL completa para un path dado.

        Raises:
            JwtRestClientError: si no hay URL base configurada. Se valida acá y no
                en el constructor para que el error ocurra dentro del manejo de
                errores del nodo, que crea el cliente antes de su `try`.
        """
        if not self.base_url:
            raise self.error_class(
                "URL del backend no configurada. Definí CROSSWALK_API_URL en el entorno."
            )
        return f"{self.base_url}{path}"

    def _poll_sleep(self, deadline: float) -> float:
        """
        Espera hasta la próxima consulta: `poll_interval`, sin pasar del `deadline`.

        `poll_timeout` es tiempo real (reloj monotónico), no la suma de las esperas: lo que
        tarda cada request cuenta. Antes se sumaba solo `poll_interval` por iteración, así
        que con requests lentos el polling duraba bastante más que `poll_timeout`.
        """
        return max(0.0, min(self.poll_interval, deadline - time.monotonic()))

    async def _poll_until(
        self,
        poll_url: str,
        is_done: Callable[[httpx.Response], bool],
        on_error: Callable[[httpx.Response], None],
    ) -> httpx.Response:
        """
        Hace polling sobre `poll_url` hasta que `is_done` sea verdadero.

        Implementa el loop de espera genérico con timeout. La condición de
        finalización y el manejo de errores son delegados a los callables.

        Args:
            poll_url: URL a consultar repetidamente.
            is_done:  Función que recibe la Response y devuelve True si el job terminó.
            on_error: Función que recibe la Response cuando hay un error real (no transitorio).

        Returns:
            La última Response que hizo que `is_done` sea True.

        Raises:
            JwtRestClientError: Si se supera el timeout.
        """
        deadline = time.monotonic() + self.poll_timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self._poll_sleep(deadline))

            response = await self._session.get(poll_url)

            if is_done(response):
                return response

            on_error(response)

        raise self.error_class(
            f"Timeout: el job en '{poll_url}' no terminó en {self.poll_timeout}s.",
            timed_out=True,
        )
