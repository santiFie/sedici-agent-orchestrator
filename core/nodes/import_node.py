"""
Nodos DryRunImport, ApproveImport e ImportToDspace — importación a DSpace (H2).

La importación es una tarea *pivot*: no se puede deshacer de forma automática.
Por eso todo lo que se puede reintentar va antes que ella:

  ValidateDspaceTarget → DryRunImport ──ok──→ ApproveImport ──aprueba──→ ImportToDspace
                              │   │                 └── rechaza → human_abort
                              │   └── 401/403 → DspaceTargetReview (HITL de credenciales)
                              └── 50X → fatal DSPACE_UNAVAILABLE · FAILED/timeout → fatal DRY_RUN_FAILED

Ningún nodo falla en silencio: cada resultado distinto de "completado" deja una
finalización en `termination` o un `dspace_target_error` para el HITL.
La importación definitiva nunca se reintenta de forma automática.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import requests
from langsmith import traceable

from core.clients.dspace_import_client import (
    DSpaceImportConfig,
    classify_dspace_error,
    connect_dspace,
    read_dspace_credentials,
    run_import_process,
)
from core.errors.report import build_error, report
from core.nodes.dspace_target_node import dspace_unavailable, target_error
from core.nodes.termination_node import build_termination
from core.utils.hitl import HitlOption, HitlRequest, KeyValueBlock, ask_human

logger = logging.getLogger(__name__)

_PHASE = "Export"
_DRY_RUN_NODE = "DryRunImport"
_APPROVE_NODE = "ApproveImport"
_IMPORT_NODE = "ImportToDspace"


def _build_import_config(state: dict, validate_only: bool) -> DSpaceImportConfig:
    """Arma la configuración de importación a partir del estado."""
    saf_dir = state["saf_output_path"]
    if not os.path.isdir(saf_dir):
        # GenerateSafToImport debería haberlo creado: es una invariante rota (nivel 3)
        raise FileNotFoundError(f"[{_IMPORT_NODE}] Directorio SAF no encontrado: '{saf_dir}'")
    return DSpaceImportConfig(
        saf_dir=saf_dir,
        collection=state["dspace_collection"],
        mapfile_path=state.get("import_mapfile_path", ""),
        validate_only=validate_only,
        exclude_bitstreams=state.get("import_exclude_bitstreams", True),
    )


def _fatal(code: str, node: str, message: str, **context: Any) -> dict[str, Any]:
    """Error fatal de la fase de exportación: termina la fase con el error como `cause` (D4)."""
    logger.error("[%s] %s: %s", node, code, message)
    return report(build_error(code, node, message, **context))


# ---------------------------------------------------------------------------
# DryRunImport
# ---------------------------------------------------------------------------

@traceable(name="DryRunImport", run_type="chain")
def dry_run_import(state: dict) -> dict[str, Any]:
    """
    Ejecuta la importación con `-v` (solo validación, sin cambios en DSpace).

    Salida:
      - Proceso COMPLETED → `dspace_target_error = None`.
      - 401/403 → `dspace_target_error` de tipo "auth" (vuelve al HITL de credenciales).
      - 50X o sin conexión → fatal `DSPACE_UNAVAILABLE` (decisión D6).
      - Proceso FAILED, timeout u otro rechazo → fatal `DRY_RUN_FAILED`.
    """
    cfg = _build_import_config(state, validate_only=True)

    try:
        client = connect_dspace(read_dspace_credentials())
        run = run_import_process(client, cfg)
    except (PermissionError, requests.RequestException) as exc:
        kind = classify_dspace_error(exc)
        if kind == "auth":
            message = f"DSpace rechazó el dry-run por autenticación o permisos: {exc}"
            logger.warning("[DryRunImport] %s", message)
            return {"dspace_target_error": target_error("auth", _DRY_RUN_NODE, message)}
        if kind == "unavailable":
            logger.error("[DryRunImport] DSpace no disponible: %s", exc)
            return dspace_unavailable(_DRY_RUN_NODE, exc, cfg.collection)
        if kind is None:
            raise
        return _fatal(
            "DRY_RUN_FAILED", _DRY_RUN_NODE, f"DSpace rechazó el dry-run: {exc}",
            collection=cfg.collection, detail=str(exc),
        )

    if run.status != "COMPLETED":
        return _fatal(
            "DRY_RUN_FAILED", _DRY_RUN_NODE,
            f"El dry-run terminó con estado {run.status} (proceso {run.process_id}):\n{run.detail}",
            collection=cfg.collection, process_id=run.process_id, detail=run.detail,
        )

    logger.info("[DryRunImport] Dry-run completado sin errores (proceso %s).", run.process_id)
    return {"dspace_target_error": None}


# ---------------------------------------------------------------------------
# ApproveImport
# ---------------------------------------------------------------------------

@traceable(name="ApproveImport", run_type="chain")
def approve_import(state: dict) -> dict[str, Any]:
    """
    HITL: el operador aprueba o rechaza la importación definitiva tras el dry-run.

    Respuestas aceptadas en `Command(resume=...)` (contrato de core/utils/hitl.py):
      - {"option_id": "approve"}: se continúa a ImportToDspace.
      - {"option_id": "reject"}:  finalización `human_abort`.
    """
    logger.info("[ApproveImport] Pausando para aprobación de la importación definitiva...")
    response = ask_human(build_approval_request(state))
    if response.option_id == "reject":
        return {
            "termination": build_termination(
                kind="human_abort",
                code="IMPORT_REJECTED",
                phase=_PHASE,
                node=_APPROVE_NODE,
                message="El operador rechazó la importación definitiva después del dry-run.",
            ),
        }
    return {}  # approve


def build_approval_request(state: dict) -> HitlRequest:
    """Arma la pregunta de ApproveImport."""
    return HitlRequest(
        kind="approve_import",
        node=_APPROVE_NODE,
        title="Aprobar la importación definitiva",
        summary="El dry-run de la importación terminó sin errores.",
        severity="warning",
        evidence=[
            KeyValueBlock(
                title="Importación",
                items={
                    "Colección": state.get("dspace_collection", ""),
                    "Paquete SAF": state.get("saf_output_path", ""),
                },
            ),
        ],
        options=[
            HitlOption(id="approve", label="Importar definitivamente a DSpace", intent="primary"),
            HitlOption(id="reject", label="Cancelar la importación del lote", intent="destructive"),
        ],
    )


# ---------------------------------------------------------------------------
# ImportToDspace
# ---------------------------------------------------------------------------

@traceable(name="ImportToDspace", run_type="chain")
def import_to_dspace(state: dict) -> dict[str, Any]:
    """
    Importación definitiva a DSpace/SEDICI vía Scripts API (tarea *pivot*).

    Entrada:
      state["saf_output_path"]           — directorio SAF
      state["dspace_collection"]         — UUID de la colección destino
      state["import_mapfile_path"]       — dónde guardar el mapfile
      state["import_exclude_bitstreams"] — excluir bitstreams (default: True)

    Salida:
      - Proceso COMPLETED → sin cambios en el estado (el mapfile se escribe en disco).
      - Rechazo antes de crear el proceso o proceso FAILED → fatal `IMPORT_FAILED`.
      - Sin respuesta confiable (50X o corte al lanzar, sin processId, timeout del
        polling) → fatal `IMPORT_OUTCOME_UNKNOWN`: DSpace pudo haber importado ítems.
    """
    cfg = _build_import_config(state, validate_only=False)

    try:
        client = connect_dspace(read_dspace_credentials())
    except (PermissionError, requests.RequestException) as exc:
        if classify_dspace_error(exc) is None:
            raise
        # Todavía no se envió nada: no hubo efectos en DSpace
        return _fatal(
            "IMPORT_FAILED", _IMPORT_NODE, f"No se pudo autenticar en DSpace: {exc}",
            collection=cfg.collection, detail=str(exc),
        )

    try:
        run = run_import_process(client, cfg)
    except requests.RequestException as exc:
        kind = classify_dspace_error(exc)
        if kind is None:
            raise
        if kind == "unavailable":
            return _fatal(
                "IMPORT_OUTCOME_UNKNOWN", _IMPORT_NODE,
                f"Se perdió la respuesta de DSpace al lanzar la importación: {exc}. "
                "Verificar en DSpace si se crearon ítems antes de reintentar.",
                collection=cfg.collection, detail=str(exc),
            )
        return _fatal(
            "IMPORT_FAILED", _IMPORT_NODE, f"DSpace rechazó la importación: {exc}",
            collection=cfg.collection, detail=str(exc),
        )

    _save_mapfile(run.mapfile, cfg.mapfile_path)

    if run.status == "FAILED":
        return _fatal(
            "IMPORT_FAILED", _IMPORT_NODE,
            f"La importación falló (proceso {run.process_id}):\n{run.detail}",
            collection=cfg.collection, process_id=run.process_id,
            mapfile_path=cfg.mapfile_path or None, detail=run.detail,
        )
    if run.status == "UNKNOWN":
        return _fatal(
            "IMPORT_OUTCOME_UNKNOWN", _IMPORT_NODE,
            f"No se pudo confirmar el resultado de la importación (proceso {run.process_id}): "
            f"{run.detail}. Verificar en DSpace si se crearon ítems antes de reintentar.",
            collection=cfg.collection, process_id=run.process_id,
            mapfile_path=cfg.mapfile_path or None, detail=run.detail,
        )

    items_imported = len(run.mapfile.splitlines()) if run.mapfile else 0
    logger.info(
        "[ImportToDSpace] Importación completada. %d ítem(s) importados a '%s'.",
        items_imported, cfg.collection,
    )
    return {}


def _save_mapfile(content: Optional[str], mapfile_path: str) -> None:
    """Guarda el mapfile en disco si hay contenido y un path definido."""
    if content and mapfile_path:
        os.makedirs(os.path.dirname(mapfile_path) or ".", exist_ok=True)
        with open(mapfile_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        logger.info("[ImportToDSpace] Mapfile guardado en: '%s'", mapfile_path)
    elif content:
        logger.info("[ImportToDSpace] Mapfile obtenido pero import_mapfile_path no definido.")
        logger.debug(content[:500])
