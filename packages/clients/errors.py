"""
Excepciones de negocio de los clientes de servicios (spec 017, D2).

El cliente traduce el protocolo del servicio (status HTTP, códigos de S3, flags de un job) a una
de estas excepciones. Quien la recibe decide qué hacer según el tipo, sin conocer el protocolo:

  - el nodo del grafo la traduce a un code del catálogo (`errors/service_codes.py`);
  - una tool MCP, a un error para el LLM;
  - la app, al estado del run o a un código HTTP.

`transient` es una marca de clase: `is_transient` (`packages/clients/transient.py`) la usa como
`retry_on` de la `RetryPolicy`. Solo son transitorias las fallas que pueden resolverse esperando.

Cada excepción concreta MUST tener un code en alguna tabla del grafo: lo verifica
`tests/unit/errors/test_service_codes.py`.
"""

from __future__ import annotations

from typing import Any, ClassVar, Optional

__all__ = [
    "AuthRejected",
    "DataRejected",
    "JobTimedOut",
    "ProtocolMismatch",
    "RequestRejected",
    "ResourceNotFound",
    "ServiceError",
    "ServiceFailed",
    "ServiceNotConfigured",
    "ServiceTimeout",
    "ServiceUnavailable",
]


class ServiceError(Exception):
    """
    Base de las excepciones de los clientes. No se lanza directo.

    Attributes:
        service:     servicio que falló (constante del cliente: "crosswalk", "deduplicator", "minio"…).
        http_status: status HTTP de la respuesta, si la hubo.
        job_id:      id del job del servicio, si la falla es de un job.
        detail:      texto crudo del servicio, para el `context` del `ErrorContract`.
    """

    transient: ClassVar[bool] = False

    def __init__(
        self,
        service: str,
        message: str,
        *,
        http_status: Optional[int] = None,
        job_id: Optional[int] = None,
        detail: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.service = service
        self.http_status = http_status
        self.job_id = job_id
        self.detail = detail


class ServiceUnavailable(ServiceError):
    """Sin conexión, error de red o sobrecarga (408, 429, 502, 503, 504, o su equivalente en S3)."""

    transient = True


class ServiceTimeout(ServiceUnavailable):
    """
    Venció el timeout de conexión o de lectura de un request.

    Hereda de `ServiceUnavailable`: los servicios que no distinguen el timeout usan el code de
    servicio caído.
    """


class JobTimedOut(ServiceError):
    """
    El servicio responde, pero el job no terminó dentro del plazo del cliente.

    `job_cancelled` indica que el cliente pidió cancelar el job al abandonarlo: no se puede
    retomar. Lo usa el propio cliente para descartar el registro del job; no cambia el code.
    """

    def __init__(self, service: str, message: str, *, job_cancelled: bool = False, **kwargs: Any) -> None:
        super().__init__(service, message, **kwargs)
        self.job_cancelled = job_cancelled


class ServiceNotConfigured(ServiceError):
    """Faltan la URL o las credenciales del servicio: no se llegó a llamarlo."""


class AuthRejected(ServiceError):
    """El servicio rechazó las credenciales (401, 403)."""


class RequestRejected(ServiceError):
    """El servicio rechazó el pedido (otro 4XX)."""


class DataRejected(RequestRejected):
    """
    El servicio rechazó los datos de un archivo enviado, y dice cuál.

    Attributes:
        file:            archivo señalado (por ejemplo, "csv_file2").
        row:             fila de datos señalada, si la nombra.
        field:           campo señalado, si lo nombra.
        backend_message: mensaje del servicio, ya extraído de su formato de error.
    """

    def __init__(
        self,
        service: str,
        message: str,
        *,
        file: Optional[str] = None,
        row: Optional[int] = None,
        field: Optional[str] = None,
        backend_message: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(service, message, **kwargs)
        self.file = file
        self.row = row
        self.field = field
        self.backend_message = backend_message


class ResourceNotFound(ServiceError):
    """No existe lo que se pidió: una colección, un bucket, un objeto."""


class ProtocolMismatch(ServiceError):
    """
    La API no es la que espera el cliente: una ruta fija que da 404, un 405, o una respuesta 2XX
    sin un campo necesario. Reintentar no sirve.
    """


class ServiceFailed(ServiceError):
    """El servicio respondió y falló: un 500, o un job que terminó `FAILED` o `CANCELLED`."""
