"""
Cliente de AIRA configurado desde el entorno (`AIRA_API_URL`, `AIRA_REQUEST_TIMEOUT`).

El cliente vive en `packages/clients/aira.py` y recibe la URL por parámetro (spec 019). Esta fábrica es
el único lugar del pipeline que la lee de su `config`.
"""

from __future__ import annotations

from typing import Optional

from packages.bulk_import.utils.config import config
from packages.clients.aira import AiraClient


def aira_client(timeout: Optional[float] = None) -> AiraClient:
    """`AiraClient` con la URL del entorno. `timeout`: por defecto el del entorno, pensado para una tanda."""
    return AiraClient(config.AIRA_API_URL, timeout=timeout or config.AIRA_REQUEST_TIMEOUT)
