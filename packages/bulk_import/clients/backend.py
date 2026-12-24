"""
Clientes del backend de herramientas (crosswalk y deduplicador) configurados desde el entorno.

Los clientes viven en `packages/clients` y reciben la URL y las credenciales por parámetro
(spec 018). Estas fábricas son el único lugar del pipeline que las lee de su `config`
(`CROSSWALK_API_URL`, `CROSSWALK_API_USERNAME`, `CROSSWALK_API_PASSWORD`). Se leen al crear cada
cliente, así un cambio del `config` vale para el próximo pedido.
"""

from __future__ import annotations

from typing import Any

from packages.bulk_import.utils.config import config
from packages.clients.crosswalk import CrosswalkClient
from packages.clients.deduplicator import DeduplicatorClient


def _backend_settings() -> dict[str, Any]:
    return {
        "base_url": getattr(config, "CROSSWALK_API_URL", "") or "",
        "username": getattr(config, "CROSSWALK_API_USERNAME", None),
        "password": getattr(config, "CROSSWALK_API_PASSWORD", None),
    }


def crosswalk_client(**options: Any) -> CrosswalkClient:
    """`CrosswalkClient` con la URL y las credenciales del entorno; `options` van al constructor."""
    return CrosswalkClient(**_backend_settings(), **options)


def deduplicator_client(**options: Any) -> DeduplicatorClient:
    """`DeduplicatorClient` con la URL y las credenciales del entorno; `options` van al constructor."""
    return DeduplicatorClient(**_backend_settings(), **options)
