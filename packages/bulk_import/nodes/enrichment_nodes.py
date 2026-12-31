"""
Nodos del subgrafo de enriquecimiento (spec 019).

Los datos los da AIRA, el servicio que consulta los catálogos (Crossref, OpenAlex, OpenLibrary y
negociación de DOI). Hay un nodo por cada nivel de confianza:

  - `EnrichMetadata` (`/enrich`) busca por DOI o ISBN y completa las celdas vacías del CSV genérico.
  - `SuggestMatches` (`/resolve`) busca por título obras parecidas para las filas que irían a cuarentena.
    Pueden ser de otra obra, aunque AIRA dé `MATCHED`: nunca se escriben en los metadatos. El
    `PreDedupSanitizer` las agrega a `pending_to_review.csv` para que las evalúe el revisor.

Qué busca `EnrichMetadata` de cada fila:
  1. por DOI;
  2. por ISBN, si no tiene DOI o ningún catálogo lo conoce. No se usa en capítulos ni ponencias, y se
     descarta si el título del catálogo es otro: el ISBN identifica al libro, no a sus partes;
  3. sin ninguno de los dos, la fila no se enriquece. Un ISSN identifica a la revista y un título
     parecido puede ser de otra obra.

Qué se escribe: solo celdas vacías, una vez y al final. Si el nodo falla, el CSV queda como estaba.

Errores (H4): las fallas de AIRA escapan del nodo. La `RetryPolicy` reintenta las transitorias y
`classify_enrichment` las traduce a un code `ENRICHMENT_*`, que pausa en el `ErrorReview` del nodo: el
operador puede seguir sin enriquecer, o sin las sugerencias. Una obra que no se encuentra, o que un catálogo no pudo
informar, no es una falla del nodo: se cuenta en `enrichment_stats`.

Reanudación (D7): los resultados quedan en un archivo por nodo (`enrichment_results.jsonl` y
`enrichment_suggestions.jsonl`), por tanda. Al volver a correr con el mismo CSV solo se consultan las filas
que faltan y las que habían dado error.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from collections import Counter
from typing import Any, AsyncIterator, Callable, Mapping, TypeVar

import pandas as pd
from langsmith import traceable

from packages.bulk_import.clients.aira import aira_client
from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.report import build_error, clear_error, report
from packages.bulk_import.errors.review import FunctionOption
from packages.bulk_import.nodes.enrichment_rules import (
    generic_columns,
    is_other_work,
    lookup_record,
    missing_columns,
    suggestion_record,
)
from packages.bulk_import.nodes.sanitizer_node import (
    common_missing_column,
    corrected_row,
    quarantine_reasons,
    read_csv,
)
from packages.bulk_import.state import State
from packages.bulk_import.utils.heartbeat import node_heartbeat
from packages.bulk_import.utils.hitl import HitlOption
from packages.bulk_import.utils.row_results import RowResults, RowResultStore, fingerprint_of
from packages.clients.aira import AiraEnricher, ConfirmedMetadata, MatchSuggestion, WorkRecord

logger = logging.getLogger(__name__)

_ENRICH_NODE = "EnrichMetadata"
_SUGGEST_NODE = "SuggestMatches"
_RESULTS_FILE = "enrichment_results.jsonl"
_SUGGESTIONS_FILE = "enrichment_suggestions.jsonl"

_Item = TypeVar("_Item", ConfirmedMetadata, MatchSuggestion)

# Estado de la fila → clave de `enrichment_stats`. Son excluyentes: suman `total`
_STAT_OF_STATUS = {
    "confirmed": "enriched",
    "partial": "partial",
    "not_found": "not_found",
    "isbn_mismatch": "isbn_mismatch",
    "no_identifier": "skipped",
    "error": "errors",
}
_CONFIRMED = frozenset({"confirmed", "partial"})
# Estado de la búsqueda → clave de `suggestion_stats`. Suman `searched`
_STAT_OF_SUGGESTION = {"matched": "matched", "ambiguous": "ambiguous", "not_found": "not_found", "error": "errors"}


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
        return _missing_csv(_ENRICH_NODE, generic_path)

    df, fingerprint = await asyncio.to_thread(_read_generic_csv, generic_path)
    rows = df.to_dict("records")
    store = RowResultStore(os.path.join(os.path.dirname(generic_path), _RESULTS_FILE))
    results = await asyncio.to_thread(_resume, store, fingerprint)
    pending = [lookup_record(position, row) for position, row in enumerate(rows) if position not in results]
    logger.info("[EnrichMetadata] %d filas; %d ya resueltas en una corrida anterior.", len(rows), len(results))

    async with aira_client() as client:
        batches = AiraEnricher(client).enrich(pending)
        await _collect(batches, results, store, lambda position, item: _row_result(rows[position], item))
    await asyncio.to_thread(_apply, df, results, generic_path, store)

    counts = Counter(_STAT_OF_STATUS[result["status"]] for result in results.values())
    stats = {"total": len(rows), **{key: counts[key] for key in _STAT_OF_STATUS.values()}}
    logger.info("[EnrichMetadata] Completado: %s", stats)
    return {"enrichment_stats": stats, "enrichment_results_path": store.path}


def _missing_csv(node: str, path: str | None) -> dict[str, Any]:
    logger.error("[%s] CSV genérico de origen no encontrado: '%s'", node, path)
    return report(build_error(
        "GENERIC_CSV_MISSING", node, f"No existe el CSV genérico a enriquecer: '{path}'.", path=path or "",
    ))


async def _collect(
    batches: AsyncIterator[list[_Item]], results: RowResults, store: RowResultStore,
    to_result: Callable[[int, _Item], dict[str, Any]],
) -> None:
    """Agrega cada tanda a `results` y al archivo apenas termina, así una falla posterior no la pierde."""
    beat = node_heartbeat()
    async for batch in batches:
        found = {int(item.record_id): to_result(int(item.record_id), item) for item in batch}
        await asyncio.to_thread(store.append, found)
        results.update(found)
        beat()


def _read_generic_csv(path: str) -> tuple[pd.DataFrame, str]:
    """El CSV genérico como texto, y el hash de su contenido."""
    with open(path, "rb") as fh:
        content = fh.read()
    return pd.read_csv(io.BytesIO(content), dtype=str).fillna(""), fingerprint_of(content)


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
    store.mark_output(fingerprint_of(content))
    temp_path = f"{path}.tmp"
    with open(temp_path, "wb") as fh:
        fh.write(content)
    os.replace(temp_path, path)


# ---------------------------------------------------------------------------
# SuggestMatches
# ---------------------------------------------------------------------------

@traceable(name="SuggestMatches", run_type="chain")
async def suggest_matches_node(state: State) -> dict[str, Any]:
    """
    Busca obras parecidas a las filas que irían a cuarentena y que `/enrich` no confirmó.

    No modifica ningún CSV. Sin filas para buscar, no llama a AIRA.

    Salida: `suggestion_stats` y `enrichment_suggestions_path`.
    """
    generic_path = state.get("generic_source_csv_path")
    if not generic_path or not await asyncio.to_thread(os.path.isfile, generic_path):
        return _missing_csv(_SUGGEST_NODE, generic_path)

    records, fingerprint = await asyncio.to_thread(_rows_to_search, generic_path, state.get("enrichment_results_path"))
    store = RowResultStore(os.path.join(os.path.dirname(generic_path), _SUGGESTIONS_FILE))
    results = await asyncio.to_thread(_resume, store, fingerprint)
    pending = [record for record in records if int(record.record_id) not in results]
    logger.info("[SuggestMatches] %d filas para buscar por título; %d sin resolver.", len(records), len(pending))

    if pending:
        async with aira_client() as client:
            await _collect(AiraEnricher(client).suggest(pending), results, store, _suggestion_result)

    counts = Counter(_STAT_OF_SUGGESTION[results[int(record.record_id)]["status"]] for record in records)
    stats = {"searched": len(records), **{key: counts[key] for key in _STAT_OF_SUGGESTION.values()}}
    logger.info("[SuggestMatches] Completado: %s", stats)
    return {"suggestion_stats": stats, "enrichment_suggestions_path": store.path}


def _rows_to_search(generic_path: str, results_path: str | None) -> tuple[list[WorkRecord], str]:
    """
    Filas que el `PreDedupSanitizer` va a apartar y que `/enrich` no confirmó (D4), y el hash del CSV.

    Si a todas les falta la misma columna, ninguna: es un problema del crosswalk y el sanitizer corta el lote.
    """
    with open(generic_path, "rb") as fh:
        fingerprint = fingerprint_of(fh.read())
    enriched = RowResultStore(results_path).load(fingerprint) if results_path else {}
    rows = [corrected_row(row)[0] for row in read_csv(generic_path).to_dict("records")]
    reasons = [quarantine_reasons(row) for row in rows]
    if common_missing_column(reasons):
        return [], fingerprint
    records = [
        suggestion_record(position, row) for position, row in enumerate(rows)
        if reasons[position] and enriched.get(position, {}).get("status") not in _CONFIRMED
    ]
    return [record for record in records if record is not None], fingerprint


def _suggestion_result(position: int, item: MatchSuggestion) -> dict[str, Any]:
    """Línea del archivo de sugerencias para una fila, con todos los candidatos."""
    return {
        "status": item.status,
        "candidates": [candidate.model_dump(mode="json") for candidate in item.candidates],
        "sources_failed": list(item.sources_failed),
    }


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
        "suggestion_stats": {},
        "enrichment_suggestions_path": None,
    }


def _skip_suggestions(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """El lote sigue con lo que completó `EnrichMetadata`. Las filas en cuarentena van sin sugerencias."""
    records, _ = _rows_to_search(state["generic_source_csv_path"], state.get("enrichment_results_path"))
    return {
        **clear_error(_SUGGEST_NODE),
        "suggestion_stats": {"omitted": len(records)},
        "enrichment_suggestions_path": None,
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

SUGGEST_REVIEW_OPTIONS = (
    FunctionOption(
        HitlOption(
            id="continue_without_aira", label="Seguir sin sugerencias",
            description="Se conserva lo que se completó por DOI o ISBN. Las filas incompletas van a revisión manual "
                        "sin obras sugeridas.",
        ),
        _skip_suggestions,
    ),
)
"""Opciones propias de `ErrorReview[SuggestMatches]`."""
