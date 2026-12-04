"""
Nodo ValidateDspaceTarget y opciones de revisión del destino de la importación (H2, H4).

Antes del dry-run se verifica que las credenciales de DSpace sean válidas y que
la colección destino exista. Si algo falla y el operador puede resolverlo, el
error queda abierto en `node_errors` y el router lo lleva a su `ErrorReview`:

  ValidateDspaceTarget ──ok──────────────────────→ DryRunImport
        │  ▲
        │  └── retry / change_collection ─────┐
        └── DSPACE_AUTH_REJECTED / COLLECTION_* → ErrorReview[ValidateDspaceTarget] ── abort → human_abort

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
from typing import Any, Mapping, Optional

import requests
from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field

from core.clients.dspace_import_client import (
    classify_dspace_error,
    connect_dspace,
    fetch_collection,
    read_dspace_credentials,
)
from core.errors.contract import ErrorContract
from core.errors.report import build_error, clear_error, report
from core.errors.review import FunctionOption
from core.utils.hitl import HitlOption

logger = logging.getLogger(__name__)

_VALIDATE_NODE = "ValidateDspaceTarget"

# Code del catálogo para cada resultado de `classify_dspace_error` que el operador puede resolver
_TARGET_CODES: dict[str, str] = {
    "auth": "DSPACE_AUTH_REJECTED",
    "not_found": "DSPACE_COLLECTION_NOT_FOUND",
    "rejected": "DSPACE_COLLECTION_INVALID",
}


def is_valid_collection_uuid(value: str) -> bool:
    """Indica si `value` es un UUID en su forma canónica (con guiones)."""
    try:
        return str(uuid.UUID(value)) == value.strip().lower()
    except (ValueError, AttributeError, TypeError):
        return False


def target_error(kind: str, node: str, message: str, collection: str, exc: Optional[BaseException] = None) -> dict[str, Any]:
    """Error del destino que el operador puede resolver (`human_recoverable`, D5): queda abierto en `node_errors`."""
    return report(build_error(
        _TARGET_CODES[kind], node, message,
        collection=collection, http_status=_http_status(exc) if exc else None, detail=str(exc) if exc else None,
    ))


def dspace_unavailable(node: str, exc: BaseException, collection: str) -> dict[str, Any]:
    """Error fatal por DSpace no disponible (decisión D6): termina la fase con el error como `cause`."""
    return report(build_error(
        "DSPACE_UNAVAILABLE", node, f"DSpace no está disponible: {exc}",
        collection=collection, http_status=_http_status(exc), detail=str(exc),
    ))


def _http_status(exc: BaseException) -> Optional[int]:
    """Status HTTP de una excepción de `requests`, si lo tiene."""
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


def _check_target(collection: str) -> None:
    """Login y GET de la colección (síncrono: el nodo lo corre en un hilo)."""
    client = connect_dspace(read_dspace_credentials())
    fetch_collection(client, collection)


@traceable(name="ValidateDspaceTarget", run_type="chain")
async def validate_dspace_target(state: dict) -> dict[str, Any]:
    """
    Valida las credenciales de DSpace y la existencia de la colección destino.

    Es idempotente: solo hace lecturas (login y GET de la colección). Las
    credenciales se leen del .env en cada ejecución.

    Salida:
      - Validación correcta → borra su error (`clear_error`).
      - Credenciales o colección inválidas → `DSPACE_AUTH_REJECTED`, `DSPACE_COLLECTION_NOT_FOUND`
        o `DSPACE_COLLECTION_INVALID` abierto (va a su `ErrorReview`).
      - DSpace no disponible (50X, sin conexión) → `DSPACE_UNAVAILABLE` (fatal).

    El cliente de DSpace es síncrono: se corre con `asyncio.to_thread` para no
    bloquear el event loop. El `TimeoutPolicy` del perfil corta la espera; si
    vence, el clasificador del perfil lo reporta como `DSPACE_UNAVAILABLE`.
    """
    collection = (state.get("dspace_collection") or "").strip()
    if not is_valid_collection_uuid(collection):
        message = f"'{collection}' no es un UUID de colección válido."
        logger.warning("[ValidateDspaceTarget] %s", message)
        return target_error("rejected", _VALIDATE_NODE, message, collection)

    try:
        await asyncio.to_thread(_check_target, collection)
    except (PermissionError, requests.RequestException) as exc:
        kind = classify_dspace_error(exc)
        if kind == "unavailable":
            logger.error("[ValidateDspaceTarget] DSpace no disponible: %s", exc)
            return dspace_unavailable(_VALIDATE_NODE, exc, collection)
        if kind is None:
            raise
        message = {
            "auth": f"DSpace rechazó las credenciales: {exc}",
            "not_found": f"La colección '{collection}' no existe en DSpace.",
            "rejected": f"DSpace rechazó la colección '{collection}': {exc}",
        }[kind]
        logger.warning("[ValidateDspaceTarget] %s", message)
        return target_error(kind, _VALIDATE_NODE, message, collection, exc)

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
"""Opción `change_collection` de los `ErrorReview` de ValidateDspaceTarget y DryRunImport."""
