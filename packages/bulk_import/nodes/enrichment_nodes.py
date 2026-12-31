"""
Nodo del subgrafo de enriquecimiento (spec 019).

`EnrichMetadata` completa las celdas vacías del CSV genérico con los datos de AIRA, el servicio que
consulta los catálogos (Crossref, OpenAlex, OpenLibrary y negociación de DOI).

Qué se busca de cada fila:
  1. por DOI;
  2. por ISBN, si no tiene DOI o ningún catálogo lo conoce. No se usa en capítulos ni ponencias, y se
     descarta si el título del catálogo es otro: el ISBN identifica al libro, no a sus partes;
  3. sin ninguno de los dos, la fila no se enriquece. Un ISSN identifica a la revista y un título
     parecido puede ser de otra obra.

Qué se escribe: solo celdas vacías, una vez y al final. Si el nodo falla, el CSV queda como estaba.

Errores (H4): las fallas de AIRA escapan del nodo. La `RetryPolicy` reintenta las transitorias y
`classify_enrichment` las traduce a un code `ENRICHMENT_*`, que pausa en `ErrorReview[EnrichMetadata]`:
el operador puede seguir sin enriquecer. Una obra que no se encuentra, o que un catálogo no pudo
informar, no es una falla del nodo: se cuenta en `enrichment_stats`.

Reanudación (D7): los resultados quedan en `enrichment_results.jsonl`, por tanda. Al volver a correr con
el mismo CSV solo se consultan las filas que faltan y las que habían dado error.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
from collections import Counter
from typing import Any, Mapping

import pandas as pd
from langsmith import traceable

from packages.bulk_import.clients.aira import aira_client
from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.errors.review import FunctionOption
from packages.bulk_import.nodes.enrichment_rules import generic_columns, is_other_work, lookup_record, missing_columns
from packages.bulk_import.state import State
from packages.bulk_import.utils.heartbeat import node_heartbeat
from packages.bulk_import.utils.hitl import HitlOption
from packages.bulk_import.utils.row_results import RowResults, RowResultStore
from packages.clients.aira import AiraEnricher, ConfirmedMetadata

logger = logging.getLogger(__name__)

_ENRICH_NODE = "EnrichMetadata"
_RESULTS_FILE = "enrichment_results.jsonl"

# Estado de la fila → clave de `enrichment_stats`. Son excluyentes: suman `total`
_STAT_OF_STATUS = {
    "confirmed": "enriched",
    "partial": "partial",
    "not_found": "not_found",
    "isbn_mismatch": "isbn_mismatch",
    "no_identifier": "skipped",
    "error": "errors",
}


def route_enrichment(state: State) -> str:
    """Conditional edge del subgrafo: `enrich` si el operador habilitó el enriquecimiento; si no, `skip`."""
    return "enrich" if state.get("enrichment_enabled", False) else "skip"


# ---------------------------------------------------------------------------
# EnrichMetadata
# ---------------------------------------------------------------------------

@traceable(name="EnrichMetadata", run_type="chain")
async def enrich_metadata_node(state: State) -> dict[str, Any]:
    """
    Completa las celdas vacías de `generic_source_csv_path` con datos confirmados por DOI o ISBN.

    Salida: `enrichment_stats` y `enrichment_results_path` (qué se encontró y qué se completó en cada
    fila).
    """
    generic_path = state.get("generic_source_csv_path")
    if not generic_path or not await asyncio.to_thread(os.path.isfile, generic_path):
        logger.error("[EnrichMetadata] CSV genérico de origen no encontrado: '%s'", generic_path)
        return report(build_error(
            "GENERIC_CSV_MISSING", _ENRICH_NODE, f"No existe el CSV genérico a enriquecer: '{generic_path}'.",
            path=generic_path or "",
        ))

    df, fingerprint = await asyncio.to_thread(_read_generic_csv, generic_path)
    rows = df.to_dict("records")
    store = RowResultStore(os.path.join(os.path.dirname(generic_path), _RESULTS_FILE))
    results = await asyncio.to_thread(_resume, store, fingerprint)
    pending = [lookup_record(position, row) for position, row in enumerate(rows) if position not in results]
    logger.info("[EnrichMetadata] %d filas; %d ya resueltas en una corrida anterior.", len(rows), len(results))

    beat = node_heartbeat()
    async with aira_client() as client:
        async for batch in AiraEnricher(client).enrich(pending):
            found = {int(item.record_id): _row_result(rows[int(item.record_id)], item) for item in batch}
            await asyncio.to_thread(store.append, found)
            results.update(found)
            beat()

    await asyncio.to_thread(_apply, df, results, generic_path, store)

    counts = Counter(_STAT_OF_STATUS[result["status"]] for result in results.values())
    stats = {"total": len(rows), **{key: counts[key] for key in _STAT_OF_STATUS.values()}}
    logger.info("[EnrichMetadata] Completado: %s", stats)
    return {"enrichment_stats": stats, "enrichment_results_path": store.path}


def _read_generic_csv(path: str) -> tuple[pd.DataFrame, str]:
    """El CSV genérico como texto, y el hash de su contenido."""
    with open(path, "rb") as fh:
        content = fh.read()
    return pd.read_csv(io.BytesIO(content), dtype=str).fillna(""), _fingerprint(content)


def _fingerprint(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _resume(store: RowResultStore, fingerprint: str) -> RowResults:
    """Filas ya resueltas para este CSV. Las que dieron error se vuelven a consultar."""
    results = {
        position: result for position, result in store.load(fingerprint).items() if result["status"] != "error"
    }
    store.start(fingerprint, results)
    return results


def _row_result(row: Mapping[str, Any], item: ConfirmedMetadata) -> dict[str, Any]:
    """
    Línea del archivo de resultados para una fila.

    `completed` son los datos que se escriben en el CSV. `source_title` y `metadata` quedan para revisar
    después si la obra del catálogo era la misma.
    """
    status, completed = item.status, {}
    if is_other_work(row, item):
        status = "isbn_mismatch"
    elif item.metadata is not None:
        completed = missing_columns(row, generic_columns(item.metadata))
    return {
        "status": status,
        "identifier": item.identifier,
        "completed": completed,
        "source_title": row.get("title", ""),
        "metadata": item.metadata.model_dump(mode="json") if item.metadata else None,
        "sources_matched": list(item.sources_matched),
        "sources_failed": list(item.sources_failed),
    }


def _apply(df: pd.DataFrame, results: RowResults, path: str, store: RowResultStore) -> None:
    """Escribe los datos completados en el CSV, de forma atómica. Sin datos nuevos, no lo toca."""
    completed = {position: result["completed"] for position, result in results.items() if result["completed"]}
    if not completed:
        return
    for column in dict.fromkeys(column for values in completed.values() for column in values):
        current = list(df[column]) if column in df.columns else [""] * len(df)
        for position, values in completed.items():
            current[position] = values.get(column, current[position])
        df[column] = current

    content = df.to_csv(index=False).encode("utf-8")
    store.mark_output(_fingerprint(content))
    temp_path = f"{path}.tmp"
    with open(temp_path, "wb") as fh:
        fh.write(content)
    os.replace(temp_path, path)


# ---------------------------------------------------------------------------
# Revisión: seguir sin AIRA (D6)
# ---------------------------------------------------------------------------

def _skip_enrichment(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """El lote sigue sin enriquecer: no se aplica nada, ni siquiera las tandas que AIRA respondió."""
    df, _ = _read_generic_csv(state["generic_source_csv_path"])
    return {
        **clear_error(_ENRICH_NODE),
        "enrichment_stats": {"total": len(df), "omitted": len(df)},
        "enrichment_results_path": None,
    }


ENRICH_REVIEW_OPTIONS = (
    FunctionOption(
        HitlOption(
            id="continue_without_aira", label="Seguir sin enriquecer",
            description="El lote se importa con los datos de la fuente. Las filas incompletas van a revisión manual.",
        ),
        _skip_enrichment,
    ),
)
"""Opciones propias de `ErrorReview[EnrichMetadata]` (`retry_later` y `abort` son genéricas)."""
