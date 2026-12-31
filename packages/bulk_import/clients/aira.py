"""
Cliente de AIRA configurado desde el entorno (`AIRA_API_URL`, `AIRA_REQUEST_TIMEOUT`).

El cliente vive en `packages/clients/aira.py` y recibe la URL por parámetro (spec 019). Esta fábrica es
el único lugar del pipeline que la lee de su `config`.
"""

from __future__ import annotations

from packages.bulk_import.utils.config import config
from packages.clients.aira import AiraClient


def aira_client() -> AiraClient:
    """`AiraClient` con la URL y el tiempo de espera del entorno."""
    return AiraClient(config.AIRA_API_URL, timeout=config.AIRA_REQUEST_TIMEOUT)
