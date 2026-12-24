"""
Cliente HTTP base con autenticación JWT lazy, para el backend de herramientas (crosswalk y
deduplicador).

Define `JwtRestClient` como Template Method. Elimina la duplicación de:
  - el manejo de la sesión HTTP con `httpx.AsyncClient`;
  - la autenticación lazy por JWT (`POST /api/auth/login/`);
  - la traducción de respuestas y errores de red a `packages.clients.errors` (`packages/clients/http.py`).

Los clientes son async: los nodos que los usan corren en el event loop y pueden llevar un
`TimeoutPolicy`. Cada request tiene un timeout de conexión y de lectura (H5); el polling espera con
`asyncio.sleep`. La sesión HTTP se cierra con `aclose()` o usando el cliente como `async with`.

La URL y las credenciales llegan por parámetro (spec 018): el cliente no lee la configuración de
nadie. Si faltan, el primer pedido lanza `ServiceNotConfigured` sin llamar al servicio; se valida
ahí y no en el constructor para que el error ocurra dentro del manejo de errores de quien lo usa.

Los clientes concretos solo implementan los métodos específicos de su dominio.
"""

from __future__ import annotations

import logging
import time
from typing import Any, ClassVar, Optional

import httpx

from packages.clients.errors import ProtocolMismatch, ServiceNotConfigured
from packages.clients.http import error_for_response, network_errors

logger = logging.getLogger(__name__)


def read_file_bytes(path: str) -> bytes:
    """Lee un archivo completo (síncrono: se llama con `asyncio.to_thread`)."""
    with open(path, "rb") as fh:
        return fh.read()


# Timeout por request: la conexión falla rápido; la lectura y la escritura
# (subida de CSVs) tienen margen. El tiempo total del job lo acota `poll_timeout`.
DEFAULT_HTTP_TIMEOUT = httpx.Timeout(60.0, connect=5.0)


class JwtRestClient:
    """
    Cliente HTTP base con autenticación JWT lazy.

    Template Method para el flujo común de los servicios REST del backend:
      1. Autenticación lazy: el token JWT se obtiene en el primer request real.
      2. Submit: sube archivos y datos via multipart/form-data.
      3. Polling: espera a que el job del servidor termine.
      4. Download: descarga el resultado del job.

    Las subclases declaran `service` (el de sus excepciones y del registro de jobs) y `label`
    (cómo se nombra el servicio en los mensajes), y concretan las URLs de los jobs.

    Attributes:
        base_url:      URL base del backend (ej. http://localhost:8000). Vacía = sin configurar.
        poll_interval: Segundos entre cada intento de polling.
        poll_timeout:  Tiempo máximo de espera total en segundos.
    """

    service: ClassVar[str]
    label: ClassVar[str]
    login_endpoint: ClassVar[str] = "/api/auth/login/"

    def __init__(
        self,
        base_url: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        *,
        poll_interval: float = 2.0,
        poll_timeout: Optional[float] = 300.0,
        http_timeout: httpx.Timeout = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.username = username
        self.password = password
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
    # API pública: autenticación
    # ------------------------------------------------------------------

    async def login(self) -> None:
        """
        Obtiene el token JWT y lo inyecta en la sesión HTTP.

        Raises:
            ServiceNotConfigured: si faltan las credenciales o la URL.
            AuthRejected: si el backend rechaza las credenciales.
            ProtocolMismatch: si la respuesta no trae el token (`access`).
            ServiceUnavailable: si el backend no responde.
        """
        if not self.username or not self.password:
            raise ServiceNotConfigured(
                self.service,
                f"Faltan las credenciales de {self.label}: definí CROSSWALK_API_USERNAME y "
                "CROSSWALK_API_PASSWORD en el entorno.",
            )

        url = self._url(self.login_endpoint)
        logger.debug("[%s] Autenticando con usuario '%s'", self.__class__.__name__, self.username)

        with self._network_errors():
            response = await self._session.post(url, json={"username": self.username, "password": self.password})

        if not response.is_success:
            raise self._response_error(response, f"Error de autenticación en {self.label}")

        access_token = response.json().get("access")
        if not access_token:
            raise ProtocolMismatch(
                self.service,
                f"La respuesta de login de {self.label} no contiene 'access'.",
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
            ServiceNotConfigured: si no hay URL base.
        """
        if not self.base_url:
            raise ServiceNotConfigured(
                self.service, f"Falta la URL de {self.label}: definí CROSSWALK_API_URL en el entorno.",
            )
        return f"{self.base_url}{path}"

    def _network_errors(self) -> Any:
        """Traduce los errores de red de `httpx` del bloque a `ServiceUnavailable` o `ServiceTimeout`."""
        return network_errors(self.service, self.label)

    def _response_error(self, response: httpx.Response, message: str, job_id: Optional[int] = None) -> Exception:
        """Excepción de la jerarquía para una respuesta que no es un éxito (`error_for_response`)."""
        return error_for_response(self.service, response, message, job_id=job_id)

    def _poll_sleep(self, deadline: float) -> float:
        """
        Espera hasta la próxima consulta: `poll_interval`, sin pasar del `deadline`.

        `poll_timeout` es tiempo real (reloj monotónico), no la suma de las esperas: lo que
        tarda cada request cuenta. Antes se sumaba solo `poll_interval` por iteración, así
        que con requests lentos el polling duraba bastante más que `poll_timeout`.
        """
        return max(0.0, min(self.poll_interval, deadline - time.monotonic()))
