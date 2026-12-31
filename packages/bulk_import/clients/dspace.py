"""
Cliente de DSpace configurado desde el entorno.

El cliente vive en `packages/clients/dspace.py` y recibe la URL y las credenciales por parámetro
(spec 020). Esta fábrica es el único lugar del pipeline que las lee (`DSPACE_BASE_URL`,
`DSPACE_EMAIL`, `DSPACE_PASSWORD`).
"""

from __future__ import annotations

import os

from dotenv import dotenv_values

from packages.clients.dspace import DSpaceClient

# .env de la raíz del proyecto (el mismo que carga langgraph.json)
_ENV_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env"))


def dspace_client() -> DSpaceClient:
    """
    `DSpaceClient` con la configuración leída en el momento de la llamada.

    El `.env` tiene prioridad sobre `os.environ`: `langgraph dev` lo carga en el entorno al arrancar
    y un `load_dotenv()` posterior no pisa esos valores, así que una corrección del operador durante
    una revisión solo se ve leyendo el archivo de nuevo. Si una clave no está en el archivo (por
    ejemplo, en Docker), se usa el entorno. Lee del disco: llamarla dentro del hilo del cliente.
    """
    file_values = dotenv_values(_ENV_PATH) if os.path.isfile(_ENV_PATH) else {}

    def _get(key: str) -> str:
        return (file_values.get(key) or os.environ.get(key) or "").strip()

    return DSpaceClient(_get("DSPACE_BASE_URL").rstrip("/"), _get("DSPACE_EMAIL"), _get("DSPACE_PASSWORD"))
