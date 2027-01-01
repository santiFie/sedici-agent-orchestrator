"""
Tablas excepción → code del catálogo, por servicio (spec 017, D4).

Los clientes de `packages.clients` lanzan excepciones con significado de negocio
(`ServiceUnavailable`, `AuthRejected`…) y el servicio que falló. Acá el grafo
decide qué code del catálogo le corresponde a cada una, según el servicio: el
catálogo es del grafo, no de los clientes.

La búsqueda recorre la jerarquía (MRO): una subclase sin entrada propia usa el
code de su clase base. Así `ServiceTimeout` da `MINIO_TIMEOUT` en MinIO, que lo
distingue, y `*_SERVICE_UNAVAILABLE` en los demás.

En `SERVICE_CODES` entran los servicios cuyo code depende del tipo de excepción y no del
nodo. DSpace tiene una tabla por nodo (spec 020, D3): un `404` es "la colección no existe" al
validar el destino y un dry-run fallido al lanzarlo. `ImportToDspace` no tiene tabla: su error
depende de si DSpace pudo haber importado ítems, y eso lo decide `SafImporter`.

Cada excepción pública de `packages.clients` y `packages.transforms` MUST estar
como clave en al menos una tabla (`tests/unit/errors/test_service_codes.py`).
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Iterable, Mapping, Optional

from packages.clients.errors import (
    AuthRejected,
    DataRejected,
    JobTimedOut,
    ProtocolMismatch,
    RequestRejected,
    ResourceNotFound,
    ServiceError,
    ServiceFailed,
    ServiceNotConfigured,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.transforms.errors import CsvReadError, SafGenerationError

ServiceCodes = Mapping[type[ServiceError], str]

_SERVICE_CODES: dict[str, ServiceCodes] = {
    "crosswalk": MappingProxyType({
        ServiceUnavailable: "CROSSWALK_SERVICE_UNAVAILABLE",
        JobTimedOut: "CROSSWALK_JOB_TIMEOUT",
        AuthRejected: "CROSSWALK_AUTH_REJECTED",
        # La descripción del code cubre las credenciales "no configuradas (CROSSWALK_API_* en .env)"
        ServiceNotConfigured: "CROSSWALK_AUTH_REJECTED",
        RequestRejected: "CROSSWALK_REQUEST_INVALID",
        ProtocolMismatch: "CROSSWALK_PROTOCOL_ERROR",
        # El job o su resultado ya no está en el servidor
        ResourceNotFound: "CROSSWALK_JOB_FAILED",
        ServiceFailed: "CROSSWALK_JOB_FAILED",
    }),
    "deduplicator": MappingProxyType({
        ServiceUnavailable: "DEDUP_SERVICE_UNAVAILABLE",
        JobTimedOut: "DEDUP_JOB_TIMEOUT",
        AuthRejected: "DEDUP_AUTH_REJECTED",
        ServiceNotConfigured: "DEDUP_AUTH_REJECTED",
        RequestRejected: "DEDUP_REQUEST_INVALID",
        # Un 400 que señala un CSV: va a la revisión con la fila señalada
        DataRejected: "DEDUP_DATA_REJECTED",
        ProtocolMismatch: "DEDUP_PROTOCOL_ERROR",
        ResourceNotFound: "DEDUP_JOB_FAILED",
        ServiceFailed: "DEDUP_JOB_FAILED",
    }),
    "minio": MappingProxyType({
        ServiceUnavailable: "MINIO_SERVICE_UNAVAILABLE",
        ServiceTimeout: "MINIO_TIMEOUT",
        AuthRejected: "MINIO_AUTH_REJECTED",
        ResourceNotFound: "MINIO_BUCKET_NOT_FOUND",
    }),
    "metadata_extractor": MappingProxyType({
        AuthRejected: "PDF_EXTRACTOR_AUTH_REJECTED",
    }),
    # Ninguno es fatal: el lote se puede importar sin enriquecer.
    "aira": MappingProxyType({
        ServiceUnavailable: "ENRICHMENT_SERVICE_UNAVAILABLE",
        ServiceFailed: "ENRICHMENT_SERVICE_FAILED",
        RequestRejected: "ENRICHMENT_CONTRACT_ERROR",
        ProtocolMismatch: "ENRICHMENT_CONTRACT_ERROR",
        # AIRA no tiene autenticación: un 401 o 403 indica que la URL apunta a otro servicio
        AuthRejected: "ENRICHMENT_CONTRACT_ERROR",
        ServiceNotConfigured: "ENRICHMENT_NOT_CONFIGURED",
    }),
}

# Vista de solo lectura, igual que el catálogo
SERVICE_CODES: Mapping[str, ServiceCodes] = MappingProxyType(_SERVICE_CODES)

DSPACE_TARGET_CODES: ServiceCodes = MappingProxyType({
    ServiceUnavailable: "DSPACE_UNAVAILABLE",
    ServiceFailed: "DSPACE_UNAVAILABLE",
    AuthRejected: "DSPACE_AUTH_REJECTED",
    ServiceNotConfigured: "DSPACE_AUTH_REJECTED",
    ResourceNotFound: "DSPACE_COLLECTION_NOT_FOUND",
    RequestRejected: "DSPACE_COLLECTION_INVALID",
    # La URL no es la de la API: se corrige en el .env y se reintenta, no es un problema de la colección
    ProtocolMismatch: "DSPACE_UNAVAILABLE",
})
"""`ValidateDspaceTarget`."""

DSPACE_DRY_RUN_CODES: ServiceCodes = MappingProxyType({
    ServiceUnavailable: "DSPACE_UNAVAILABLE",
    ServiceFailed: "DSPACE_UNAVAILABLE",
    AuthRejected: "DSPACE_AUTH_REJECTED",
    ServiceNotConfigured: "DSPACE_AUTH_REJECTED",
    ResourceNotFound: "DRY_RUN_FAILED",
    RequestRejected: "DRY_RUN_FAILED",
    ProtocolMismatch: "DRY_RUN_FAILED",
})
"""`DryRunImport`."""

TRANSFORM_CODES: Mapping[type[Exception], str] = MappingProxyType({
    SafGenerationError: "SAF_GENERATION_FAILED",
    CsvReadError: "CSV_UNREADABLE",
})
"""Excepciones de `packages.transforms` (spec 021): no dependen de un servicio, así que es una sola tabla."""


def service_code(exc: BaseException, services: Iterable[str]) -> Optional[str]:
    """
    Code del catálogo para una excepción de `packages.clients`.

    Devuelve None si `exc` no es un `ServiceError`, si su servicio no está en `services`
    (los que usa el nodo) o si ni su clase ni sus bases tienen code en la tabla del servicio.
    """
    if not isinstance(exc, ServiceError) or exc.service not in services:
        return None
    return code_for(exc, SERVICE_CODES.get(exc.service, {}))


def code_for(exc: ServiceError, codes: ServiceCodes) -> Optional[str]:
    """Code de `exc` en la tabla `codes`: el de su clase o el de la base más cercana."""
    for cls in type(exc).__mro__:
        if cls in codes:
            return codes[cls]
    return None
