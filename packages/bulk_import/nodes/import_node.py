"""
Nodos DryRunImport, ApproveImport e ImportToDspace — importación a DSpace (H2).

La importación es una tarea *pivot*: no se puede deshacer de forma automática.
Por eso todo lo que se puede reintentar va antes que ella:

  ValidateDspaceTarget → DryRunImport ──ok──→ ApproveImport ──aprueba──→ ImportToDspace
                              │   │                 └── rechaza → human_abort
                              │   └── 50X/sin conexión (agotados los reintentos)
                              │         → ErrorReview[DryRunImport] → ValidateDspaceTarget
                              └── 401/403 → fatal DSPACE_AUTH_REJECTED · FAILED/timeout → fatal DRY_RUN_FAILED

El login, el envío y la espera del proceso están en `packages/clients/dspace_import.py`
(`SafImporter`, spec 020). Estos nodos traducen el resultado al estado y al catálogo de errores.

Ningún nodo falla en silencio: cada resultado distinto de "completado" deja un
`ErrorContract`, abierto en `node_errors` (para su `ErrorReview`) o como causa
de la finalización en `termination`.
La importación definitiva nunca se reintenta de forma automática.

LangGraph puede volver a correr un nodo si el proceso murió antes de guardar el checkpoint. Para no
importar dos veces, `SafImporter` deja `import_launch_<hash>.json` en el workspace antes de enviar el
lote. Si ya existe, no lo reenvía: espera el mismo proceso e informa su resultado o, si no conoce el
id, `IMPORT_OUTCOME_UNKNOWN` (H7). El hash identifica el lote (contenido del SAF y colección): otro
lote en el mismo workspace se importa igual.

El cliente de DSpace es síncrono: DryRunImport e ImportToDspace lo corren con
`asyncio.to_thread` para no bloquear el event loop, y su perfil les da un
`TimeoutPolicy`. Si vence, el hilo sigue hasta que termine su request; el
clasificador del perfil reporta `DRY_RUN_FAILED` o `IMPORT_OUTCOME_UNKNOWN`.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import os
from typing import Any, Mapping, Optional

from langgraph.graph import END
from langsmith import traceable

from packages.bulk_import.clients.dspace import dspace_client
from packages.bulk_import.errors.context import sanitize_detail
from packages.bulk_import.errors.intent import CONTINUE, TERMINATE, Intent
from packages.bulk_import.errors.profiles import get_profile, resolve_intent
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.errors.review import FunctionOption, HumanReview, OptionHandler
from packages.bulk_import.nodes.termination_node import build_termination
from packages.bulk_import.state import BatchSummary, ImportApproval
from packages.bulk_import.utils.hitl import CodeBlock, HitlOption, HitlRequest, KeyValueBlock, TextBlock
from packages.clients.dspace_import import ImportResult, SafBatch, SafImporter

logger = logging.getLogger(__name__)

_PHASE = "Export"
_DRY_RUN_NODE = "DryRunImport"
_APPROVE_NODE = "ApproveImport"
_IMPORT_NODE = "ImportToDspace"


def _saf_batch(state: Mapping[str, Any]) -> SafBatch:
    """Lote a importar. Un SAF inexistente es una invariante rota: la excepción escapa (nivel 3)."""
    return SafBatch(
        saf_dir=state["saf_output_path"],
        collection=state["dspace_collection"].strip(),  # igual que ValidateDspaceTarget
        exclude_bitstreams=state.get("import_exclude_bitstreams", True),
    )


def _fatal(code: str, node: str, message: str, **context: Any) -> dict[str, Any]:
    """Error fatal de la fase de exportación: termina la fase con el error como `cause` (D4)."""
    logger.error("[%s] %s: %s", node, code, message)
    return report(build_error(code, node, message, **context))


# ---------------------------------------------------------------------------
# DryRunImport
# ---------------------------------------------------------------------------

def _run_dry_run(state: Mapping[str, Any]) -> ImportResult:
    """Síncrono (disco y red): el nodo lo corre en un hilo."""
    return SafImporter(dspace_client()).dry_run(_saf_batch(state))


@traceable(name="DryRunImport", run_type="chain")
async def dry_run_import(state: dict) -> dict[str, Any]:
    """
    Ejecuta la importación con `-v` (solo validación, sin cambios en DSpace).

    Salida:
      - Proceso COMPLETED → borra su error y guarda el `ImportApproval` que verá ApproveImport.
      - Proceso FAILED o sin resultado → fatal `DRY_RUN_FAILED`.
      - Falla de DSpace al iniciar sesión o al lanzar → la excepción del cliente escapa. La
        `RetryPolicy` reintenta lo transitorio (el dry-run no cambia nada en DSpace) y el
        clasificador del perfil le asigna el code (`DSPACE_DRY_RUN_CODES`).
    """
    run = await asyncio.to_thread(_run_dry_run, state)
    collection, saf_dir = state["dspace_collection"], state["saf_output_path"]

    if run.status != "COMPLETED":
        return _fatal(
            "DRY_RUN_FAILED", _DRY_RUN_NODE,
            f"El dry-run terminó con estado {run.status} (proceso {run.process_id}):\n{run.detail}",
            collection=collection, process_id=run.process_id, detail=run.detail,
        )

    logger.info("[DryRunImport] Dry-run completado sin errores (proceso %s).", run.process_id)
    approval = ImportApproval(
        collection=collection,
        process_id=run.process_id,
        item_count=await asyncio.to_thread(_count_saf_items, saf_dir),
        saf_path=saf_dir,
        log_summary=sanitize_detail(run.detail or ""),
        omitted_columns=state.get("sedici_omitted_columns") or [],
        batch_summary=await asyncio.to_thread(build_batch_summary, state),
    )
    return {**clear_error(_DRY_RUN_NODE), "import_approval": approval}


def _count_saf_items(saf_dir: str) -> int:
    """Cantidad de ítems del paquete SAF (un subdirectorio por ítem)."""
    return sum(1 for entry in os.scandir(saf_dir) if entry.is_dir())


def _count_csv_rows(path: Optional[str]) -> Optional[int]:
    """
    Filas de datos de un CSV (sin el header), o None si la etapa que lo escribe no corrió.

    Usa el módulo `csv` para contar bien los campos con saltos de línea. El CSV de origen
    puede venir de afuera en otra codificación: para contar filas alcanza con reemplazar
    los bytes inválidos.
    """
    if not path or not os.path.isfile(path):
        return None
    with open(path, newline="", encoding="utf-8", errors="replace") as fh:
        return max(sum(1 for _ in csv.reader(fh)) - 1, 0)


def build_batch_summary(state: Mapping[str, Any]) -> BatchSummary:
    """
    Recorrido del lote para que el operador lo vea antes de la importación (ítem 16 del plan de cierre).

    Lee los artefactos que dejaron las fases anteriores en el workspace; síncrono, se corre en un hilo.
    """
    from_pdfs = state.get("input_source_type") == "pdf_minio"
    sent = _count_csv_rows(state.get("dedup_source_csv_path"))
    reconciled = _count_csv_rows(state.get("reconciled_csv_path"))
    return BatchSummary(
        source_rows=_count_csv_rows(state.get("source_csv_path")),
        pdf_quarantined=(_count_csv_rows(state.get("pdf_quarantine_path")) or 0) if from_pdfs else None,
        pending_review=_count_csv_rows(state.get("pending_to_review_csv_path")) or 0,
        sent_to_dedup=sent,
        reconciled=reconciled,
        duplicates_discarded=sent - reconciled if sent is not None and reconciled is not None else None,
        enrichment=dict(state.get("enrichment_stats") or {}) if state.get("enrichment_enabled") else {},
        suggestions=dict(state.get("suggestion_stats") or {}) if state.get("enrichment_enabled") else {},
    )


# Etiquetas del bloque "Resumen del lote", en el orden del recorrido
_SUMMARY_LABELS = {
    "source_rows": "Filas de la fuente",
    "pdf_quarantined": "PDFs que no se pudieron extraer",
    "pending_review": "Filas apartadas para revisión manual",
    "sent_to_dedup": "Filas enviadas al Deduplicador",
    "duplicates_discarded": "Descartadas como duplicadas",
    "reconciled": "Filas que quedan para importar",
}


# Etiquetas del bloque "Enriquecimiento": claves de `enrichment_stats`
_ENRICHMENT_LABELS = {
    "total": "Filas del lote",
    "enriched": "Encontradas en los catálogos",
    "partial": "Encontradas, pero algún catálogo no respondió",
    "not_found": "No están en los catálogos",
    "isbn_mismatch": "Descartadas: el ISBN es de otra obra",
    "skipped": "Sin DOI ni ISBN",
    "errors": "No se pudieron consultar",
    "omitted": "Sin enriquecer por decisión del operador",
}

# Etiquetas del bloque "Sugerencias para la revisión manual": claves de `suggestion_stats`
_SUGGESTION_LABELS = {
    "searched": "Filas buscadas por título",
    "matched": "Con una obra que coincide",
    "ambiguous": "Con obras parecidas",
    "not_found": "Sin obras parecidas",
    "errors": "No se pudieron buscar",
    "omitted": "Sin buscar por decisión del operador",
}


def _batch_summary_blocks(summary: BatchSummary) -> list[KeyValueBlock]:
    """Bloques de evidencia del resumen; se omiten las etapas que no corrieron."""
    items = {
        label: getattr(summary, field)
        for field, label in _SUMMARY_LABELS.items()
        if getattr(summary, field) is not None
    }
    blocks = [KeyValueBlock(title="Resumen del lote", items=items)]
    if summary.enrichment:
        blocks.append(KeyValueBlock(
            title="Enriquecimiento",
            items={_ENRICHMENT_LABELS.get(key, key): value for key, value in summary.enrichment.items()},
        ))
    if any(summary.suggestions.values()):
        blocks.append(KeyValueBlock(
            title="Sugerencias para la revisión manual",
            items={_SUGGESTION_LABELS.get(key, key): value for key, value in summary.suggestions.items()},
        ))
    return blocks


# ---------------------------------------------------------------------------
# ApproveImport
# ---------------------------------------------------------------------------

def _reject(approval: ImportApproval, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "termination": build_termination(
            kind="human_abort",
            code="IMPORT_REJECTED",
            phase=_PHASE,
            node=_APPROVE_NODE,
            message="El operador rechazó la importación definitiva después del dry-run.",
        ),
    }


class ApproveImportReview(HumanReview[ImportApproval]):
    """
    HITL: el operador aprueba o rechaza la importación definitiva tras el dry-run (D26).

    El tema es el `ImportApproval` que dejó DryRunImport, así que el operador ve
    la evidencia del dry-run antes de la acción *pivot*. Respuestas aceptadas en
    `Command(resume=...)` (contrato de packages/bulk_import/utils/hitl.py):
      - {"option_id": "approve"}: CONTINUE → ImportToDspace.
      - {"option_id": "reject"}:  TERMINATE con finalización `human_abort`.
    """

    _INTENTS: dict[str, Intent] = {"approve": CONTINUE, "reject": TERMINATE}

    def __init__(self) -> None:
        super().__init__(_APPROVE_NODE)
        self._handlers: list[OptionHandler[ImportApproval]] = [
            FunctionOption(
                HitlOption(id="approve", label="Importar definitivamente a DSpace", intent="primary"),
                lambda approval, values, state: {},
            ),
            FunctionOption(
                HitlOption(id="reject", label="Cancelar la importación del lote", intent="destructive"),
                _reject,
            ),
        ]

    def subject(self, state: Mapping[str, Any]) -> ImportApproval:
        return state["import_approval"]

    def request(self, subject: ImportApproval, state: Mapping[str, Any], options: list[HitlOption]) -> HitlRequest:
        evidence = [
            KeyValueBlock(
                title="Importación",
                items={
                    "Colección": subject.collection,
                    "Paquete SAF": subject.saf_path,
                    "Ítems a importar": subject.item_count,
                    "Proceso del dry-run": subject.process_id,
                },
            ),
            *_batch_summary_blocks(subject.batch_summary),
        ]
        if subject.omitted_columns:
            evidence.append(TextBlock(
                title="Columnas de la fuente que NO se importan",
                text=(
                    "No se encontró un metadato de SEDICI para estas columnas, así que sus datos no van a "
                    f"estar en los ítems: {', '.join(subject.omitted_columns)}."
                ),
            ))
        if subject.log_summary:
            evidence.append(CodeBlock(title="Log del dry-run", code=subject.log_summary))
        return HitlRequest(
            kind="approve_import",
            node=_APPROVE_NODE,
            title="Aprobar la importación definitiva",
            summary="El dry-run de la importación terminó sin errores.",
            severity="warning",
            evidence=evidence,
            options=options,
        )

    def handlers(self, subject: ImportApproval, state: Mapping[str, Any]) -> list[OptionHandler[ImportApproval]]:
        return self._handlers

    def intent(self, option_id: str, subject: ImportApproval) -> Intent:
        return self._INTENTS[option_id]

    def resolve(self, intent: Intent, state: Mapping[str, Any]) -> str:
        return resolve_intent(_APPROVE_NODE, intent)

    def destinations(self) -> tuple[str, ...]:
        return (get_profile(_APPROVE_NODE).continue_to, END)


approve_import = ApproveImportReview()


# ---------------------------------------------------------------------------
# ImportToDspace
# ---------------------------------------------------------------------------

def _run_import(state: Mapping[str, Any]) -> ImportResult:
    """Síncrono (disco y red): el nodo lo corre en un hilo."""
    batch = _saf_batch(state)
    workspace = state.get("workspace_dir") or os.path.dirname(os.path.abspath(batch.saf_dir))
    return SafImporter(dspace_client()).import_batch(
        batch, workspace=workspace, mapfile_path=state.get("import_mapfile_path") or None,
    )


@traceable(name="ImportToDspace", run_type="chain")
async def import_to_dspace(state: dict) -> dict[str, Any]:
    """
    Importación definitiva a DSpace/SEDICI vía Scripts API (tarea *pivot*).

    Entrada:
      state["saf_output_path"]           — directorio SAF
      state["dspace_collection"]         — UUID de la colección destino
      state["workspace_dir"]             — dónde vive el registro de envío (default: junto al SAF)
      state["import_mapfile_path"]       — dónde guardar el mapfile
      state["import_exclude_bitstreams"] — excluir bitstreams (default: True)

    Salida:
      - COMPLETED → sin cambios en el estado (el mapfile se escribe en disco).
      - FAILED (no se envió, DSpace lo rechazó o el proceso falló) → fatal `IMPORT_FAILED`.
      - UNKNOWN (DSpace pudo haber importado ítems) → fatal `IMPORT_OUTCOME_UNKNOWN`.
    """
    run = await asyncio.to_thread(_run_import, state)
    if run.status == "COMPLETED":
        logger.info(
            "[ImportToDspace] Importación completada en '%s' (proceso %s): %d ítem(s) en el mapfile.",
            state["dspace_collection"], run.process_id, len((run.mapfile or "").splitlines()),
        )
        return {}

    process = f" (proceso {run.process_id})" if run.process_id else ""
    context = {
        "collection": state["dspace_collection"], "process_id": run.process_id,
        "mapfile_path": state.get("import_mapfile_path") or None, "detail": run.detail,
    }
    if run.status == "FAILED":
        return _fatal("IMPORT_FAILED", _IMPORT_NODE, f"La importación falló{process}:\n{run.detail}", **context)
    return _fatal(
        "IMPORT_OUTCOME_UNKNOWN", _IMPORT_NODE,
        f"No se pudo confirmar el resultado de la importación{process}:\n{run.detail}", **context,
    )
