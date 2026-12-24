"""
Clientes de los servicios externos (spec 017).

Acá vive el I/O con los servicios (crosswalk, deduplicador, DSpace, MinIO, extractor de
metadatos, proveedores de enriquecimiento). Los clientes traducen el protocolo de cada servicio
a las excepciones de `packages.clients.errors`.

Frontera: este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`,
`packages.platform` ni `apps`. Lo importan el pipeline, el MCP de DSpace y la app
(`tests/unit/test_package_boundaries.py`).
"""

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
from packages.clients.transient import is_transient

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
    "is_transient",
]
