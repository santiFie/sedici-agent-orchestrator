"""
Nodo Deduplicate — Paso 3 del pipeline.

Envía al Deduplicador las dos copias que preparó el `PreDedupSanitizer`
(`dedup_sedici_csv_path` como `csv_file1` y `dedup_source_csv_path` como
`csv_file2`) para detectar posibles duplicados entre los ítems a importar y los
ítems en SEDICI. Si no hay copias (el nodo se llamó sin el sanitizer), envía los
CSV genéricos.

Errores (H4): la excepción del servicio se propaga sin capturar. La `RetryPolicy`
del perfil reintenta las transitorias y el `error_handler` la traduce a un
`ErrorContract` con `classify_deduplicate` (camino 2 de D9). El nodo solo reporta
la falla de dominio que conoce: no poder escribir el resultado.

Tiempo: la deduplicación compara todos contra todos y puede durar horas con un export grande de
SEDICI. El nodo no tiene un tope de tiempo total: el cliente espera mientras el `progress` del job
avance y el nodo le pasa su heartbeat, que mantiene vivo el `idle_timeout` de LangGraph (ver el
perfil de `Deduplicate`). Si el job deja de avanzar, el cliente falla con `timed_out` y se clasifica
como `DEDUP_JOB_TIMEOUT`.

Reanudación (H7): el job queda registrado junto al CSV de salida. Si el nodo vuelve a correr con las
mismas entradas (reintento, "reintentar más tarde", caída del proceso), retoma ese job en lugar de
recalcular la deduplicación.
"""

from __future__ import annotations

import asyncio
import csv
import logging
import os
from typing import Any, Callable, Mapping

import pandas as pd
from langgraph.runtime import get_runtime
from langsmith import traceable

from packages.bulk_import.clients.deduplicator_client import DeduplicatorClient
from packages.bulk_import.clients.job_record import JobRecordStore
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.nodes.crosswalk_nodes import _save_csv

logger = logging.getLogger(__name__)

_NODE = "Deduplicate"


@traceable(name="Deduplicate", run_type="chain")
async def deduplicate(state: dict) -> dict[str, Any]:
    """
    Paso 3 — Deduplicación de ítems a importar contra SEDICI.

    El Deduplicador devuelve un CSV con los identificadores de los documentos
    del repositorio origen y sus posibles duplicados en SEDICI, junto con
    un porcentaje de similitud para cada detección.
    """
    source_name = state.get("source_name", "origen")
    logger.info(
        "[Deduplicate] Iniciando deduplicación para '%s'...", source_name
    )

    sedici_csv = dedup_input_path(state, "csv_file1")
    source_csv = dedup_input_path(state, "csv_file2")
    await asyncio.to_thread(_log_csv_columns, sedici_csv, "SEDICI")
    await asyncio.to_thread(_log_csv_columns, source_csv, "origen")

    output_path = state["dedup_output_csv_path"]
    client = DeduplicatorClient()
    try:
        csv_bytes = await client.detect_duplicates(
            csv_file1_path=sedici_csv,
            csv_file2_path=source_csv,
            source_name=source_name,
            on_progress=_heartbeat(),
            job_store=JobRecordStore.for_output(output_path),
        )
    finally:
        await client.aclose()

    try:
        result = await asyncio.to_thread(_save_csv, csv_bytes, output_path)
    except OSError as exc:
        logger.error("[Deduplicate] No se pudo escribir el resultado: %s", exc)
        return report(build_error(
            "DEDUP_OUTPUT_WRITE_FAILED", _NODE, f"No se pudo escribir el resultado en '{output_path}': {exc}",
            output_path=output_path, detail=str(exc),
        ))
    logger.info("[Deduplicate] %s", result)
    return clear_error(_NODE)


# ---------------------------------------------------------------------------
# Helpers internos
# ---------------------------------------------------------------------------

# Archivo del pedido → (copia del sanitizer, CSV genérico)
_INPUT_KEYS = {
    "csv_file1": ("dedup_sedici_csv_path", "generic_sedici_csv_path"),
    "csv_file2": ("dedup_source_csv_path", "generic_source_csv_path"),
}


def dedup_input_path(state: Mapping[str, Any], target: str) -> str:
    """
    CSV que se envía al Deduplicador como `target` (`csv_file1` o `csv_file2`):
    la copia que preparó el `PreDedupSanitizer` si existe; si no (nodo llamado
    sin el sanitizer), el genérico.
    """
    copy_key, generic_key = _INPUT_KEYS[target]
    copy_path = state.get(copy_key)
    if copy_path and os.path.isfile(copy_path):
        return copy_path
    return state[generic_key]


def _heartbeat() -> Callable[[float], None]:
    """
    Callback de progreso que late en el `idle_timeout` del nodo.

    Fuera de un grafo (llamada directa al nodo, `run_pipeline_until_step`) no hay runtime y el
    callback no hace nada.
    """
    try:
        beat = get_runtime().heartbeat
    except Exception:  # noqa: BLE001 - sin contexto de ejecución de LangGraph
        return lambda _progress: None
    return lambda _progress: beat()


def _log_csv_columns(csv_path: str, label: str) -> None:
    """Registra en el log las columnas del CSV para diagnóstico."""
    try:
        with open(csv_path, newline="", encoding="utf-8") as fh:
            fieldnames = csv.DictReader(fh).fieldnames
        logger.debug("[Deduplicate] Columnas CSV %s: %s", label, fieldnames)
    except Exception as exc:
        logger.warning("[Deduplicate] No se pudo leer columnas de '%s': %s", csv_path, exc)
