"""
Nodo ValidateDspaceTarget y opciones de revisión del destino de la importación (H2, H4).

Antes del dry-run se verifica que las credenciales de DSpace sean válidas y que
la colección destino exista. Si algo falla y el operador puede resolverlo, el
error queda abierto en `node_errors` y el router lo lleva a su `ErrorReview`:

  ValidateDspaceTarget ──ok──────────────────────→ DryRunImport
        │  ▲
        │  └── retry_later / change_collection ───┐
        ├── DSPACE_UNAVAILABLE / COLLECTION_* → ErrorReview[ValidateDspaceTarget] ── abort → human_abort
        └── DSPACE_AUTH_REJECTED → fatal (D7 de H6)

DryRunImport tiene su propio `ErrorReview[DryRunImport]`; las dos revisiones
vuelven siempre a ValidateDspaceTarget (punto de reanudación "dspace_target", D21).

La validación y la revisión están en nodos separados a propósito: al reanudar un
`interrupt()`, LangGraph re-ejecuta el nodo entero. Si la validación estuviera
en el mismo nodo, una validación que ahora pasa (el operador ya corrigió el
.env) saltearía el `interrupt()` y descartaría su respuesta (H3).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Mapping

from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field

from packages.bulk_import.clients.dspace import dspace_client
from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.errors.review import FunctionOption
from packages.bulk_import.utils.hitl import HitlOption

logger = logging.getLogger(__name__)

_VALIDATE_NODE = "ValidateDspaceTarget"


def is_valid_collection_uuid(value: str) -> bool:
    """Indica si `value` es un UUID en su forma canónica (con guiones)."""
    try:
        return str(uuid.UUID(value)) == value.strip().lower()
    except (ValueError, AttributeError, TypeError):
        return False


def _check_target(collection: str) -> None:
    """Login y GET de la colección (síncrono: el nodo lo corre en un hilo)."""
    client = dspace_client()
    client.login()
    client.get_collection(collection)


@traceable(name="ValidateDspaceTarget", run_type="chain")
async def validate_dspace_target(state: dict) -> dict[str, Any]:
    """
    Valida las credenciales de DSpace y la existencia de la colección destino.

    Es idempotente: solo hace lecturas (login y GET de la colección). Las
    credenciales se leen del .env en cada ejecución.

    Salida:
      - Validación correcta → borra su error (`clear_error`).
      - La colección no es un UUID → `DSPACE_COLLECTION_INVALID` abierto (va a su `ErrorReview`).
      - Falla de DSpace → la excepción del cliente escapa. La `RetryPolicy` reintenta lo transitorio
        y el clasificador del perfil le asigna el code (`DSPACE_TARGET_CODES`).

    El cliente de DSpace es síncrono: se corre con `asyncio.to_thread` para no
    bloquear el event loop. El `TimeoutPolicy` del perfil corta la espera; si
    vence, el clasificador del perfil lo reporta como `DSPACE_UNAVAILABLE`.
    """
    collection = (state.get("dspace_collection") or "").strip()
    if not is_valid_collection_uuid(collection):
        message = f"'{collection}' no es un UUID de colección válido."
        logger.warning("[ValidateDspaceTarget] %s", message)
        return report(build_error("DSPACE_COLLECTION_INVALID", _VALIDATE_NODE, message, collection=collection))

    await asyncio.to_thread(_check_target, collection)
    logger.info("[ValidateDspaceTarget] Credenciales y colección '%s' válidas.", collection)
    return clear_error(_VALIDATE_NODE)


# ---------------------------------------------------------------------------
# Opción de revisión: cambiar la colección destino
# ---------------------------------------------------------------------------

class ChangeCollectionFields(BaseModel):
    """Campos de la opción `change_collection`."""

    model_config = ConfigDict(extra="forbid")

    collection: uuid.UUID = Field(title="UUID de la colección destino")


def _change_collection(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """Corrige la entrada que lee ValidateDspaceTarget, el destino de la opción (regla de datos de D21)."""
    return {**clear_error(err.node), "dspace_collection": values["collection"]}


CHANGE_COLLECTION = FunctionOption(
    HitlOption(id="change_collection", label="Usar otra colección", fields=ChangeCollectionFields),
    _change_collection,
)
"""Opción `change_collection` de `ErrorReview[ValidateDspaceTarget]`."""
