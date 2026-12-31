"""
Nodos de Crosswalk — Pasos 2a, 2b y 5 del pipeline.

Encapsula los tres nodos que ejecutan un crosswalk sobre CSVs:
  - map_source_to_generic:  CSV origen → formato genérico (Paso 2a)
  - map_sedici_to_generic:  CSV SEDICI → formato genérico (Paso 2b)
  - map_to_sedici_format:   CSV reconciliado → formato SEDICI (Paso 5)

La invocación a la API REST del backend está en `CrosswalkRunner`
(`packages/clients/crosswalk.py`), que no depende del grafo. Sus excepciones
(`packages.clients.errors`) se propagan sin envolver: la `RetryPolicy` reconoce
las transitorias y el `error_handler` las traduce por tipo.

Los nodos son async porque el cliente de crosswalk lo es: así corren en el
event loop y su perfil puede llevar un `TimeoutPolicy` (F3 del plan async).
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
from typing import Any

import pandas as pd
from langsmith import traceable

from packages.bulk_import.clients.backend import crosswalk_client
from packages.bulk_import.errors.context import MAX_SAMPLE_ROWS
from packages.bulk_import.errors.report import build_error, report
from packages.bulk_import.nodes.crosswalk_base.helpers import (
    build_value_joiner,
    multi_value_source_columns,
    read_crosswalk_config,
    save_crosswalk_config_json,
)
from packages.bulk_import.nodes.dedup_input_rules import is_missing
from packages.bulk_import.nodes.target_crosswalk_agent.helpers import fill_from_catalog
from packages.clients.crosswalk import CrosswalkRunner

logger = logging.getLogger(__name__)


# Runner del crosswalk (`packages/clients`), con el cliente configurado desde el entorno.
# No tiene estado: es seguro reusarlo. La fábrica se busca en cada llamada (lambda) para que
# reemplazar `crosswalk_client` en este módulo alcance al runner.
_runner = CrosswalkRunner(lambda: crosswalk_client())


def _save_csv(csv_bytes: bytes, output_path: str) -> dict[str, Any]:
    """
    Escribe csv_bytes en output_path y devuelve un resumen de lo escrito.

    Helper utilitario usado por el nodo de deduplicación.

    Raises:
        OSError: si no se puede escribir el archivo. Antes de H4 se devolvía
            `{"error": ...}` y el error se perdía; ahora lo reporta el nodo.
    """
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    with open(output_path, "wb") as fh:
        fh.write(csv_bytes)
    row_count = max(0, len(csv_bytes.split(b"\n")) - 2)
    return {"status": "ok", "csv_path": output_path, "row_count": row_count}


# Separador literal que deja los valores como están: no aparece en los datos
_NO_SEPARATOR = "||"


def prepare_separated_source(csv_path: str, config_path: str, output_dir: str) -> tuple[str, str]:
    """
    Separa los autores y los temas de la fuente antes de enviarla al servicio de crosswalk.

    El motor aplica el separador del config a todas las columnas, así que también partía títulos y
    resúmenes ("75 GeV" → "75 Ge|V", o un título con ";") y el Deduplicador los comparaba mal. Acá se
    separan solo las columnas de autores y temas, y el servicio recibe un config sin separador.

    Returns:
        `(CSV, config)` para enviar: copias en `output_dir`, o los originales si no hay nada que
        separar. El config original no se modifica: `MetadataReconciliation` usa su separador.
    """
    mappings, options = read_crosswalk_config(config_path)
    has_separator = bool(options.get("separator_regex")) or options.get("original_separator") != _NO_SEPARATOR
    join_values = build_value_joiner(options) if has_separator else None
    if join_values is None:
        return csv_path, config_path

    # Misma lectura que el servicio: UTF-8 con o sin BOM, o latin-1, y el delimitador del config
    with open(csv_path, "rb") as fh:
        raw = fh.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    delimiter = options.get("file_delimiter") or ","
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    header = rows[0] if rows else []
    columns = set(multi_value_source_columns(mappings, header))
    positions = [i for i, name in enumerate(header) if name in columns]
    for row in rows[1:]:
        for i in positions:
            if i < len(row):
                row[i] = join_values(row[i])

    os.makedirs(output_dir or ".", exist_ok=True)
    separated_csv = os.path.join(output_dir, "source_separated.csv")
    with open(separated_csv, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, delimiter=delimiter).writerows(rows)

    neutral = {key: value for key, value in options.items() if key != "separator_regex"}
    separated_config = save_crosswalk_config_json(
        mappings, {**neutral, "original_separator": _NO_SEPARATOR},
        os.path.join(output_dir, "source_separated_config.json"),
    )
    return separated_csv, separated_config


# ---------------------------------------------------------------------------
# Nodos del grafo
# ---------------------------------------------------------------------------

@traceable(name="MapSourceToGeneric", run_type="chain")
async def map_source_to_generic(state: dict) -> dict[str, Any]:
    """
    Paso 2a (crosswalk) — Mapea el CSV del repositorio origen al formato
    genérico entendido por el Deduplicador. Solo se separan los autores y los temas.
    """
    output_path = state["generic_source_csv_path"]
    csv_path, config_path = await asyncio.to_thread(
        prepare_separated_source, state["source_csv_path"], state["source_crosswalk_config"],
        os.path.dirname(output_path),
    )
    result = await _runner.run(
        csv_input_path=csv_path,
        config_json_path=config_path,
        csv_output_path=output_path,
    )
    logger.info("[MapSourceToGeneric] %s", result)
    return {}


@traceable(name="MapSediciToGeneric", run_type="chain")
async def map_sedici_to_generic(state: dict) -> dict[str, Any]:
    """
    Paso 2b — Mapea el CSV exportado de SEDICI al formato genérico
    entendido por el Deduplicador.
    """
    result = await _runner.run(
        csv_input_path=state["repository_csv_path"],
        config_json_path=state["sedici_crosswalk_config"],
        csv_output_path=state["generic_sedici_csv_path"],
    )
    logger.info("[MapSediciToGeneric] %s", result)
    return {}


@traceable(name="MapToSediciFormat", run_type="chain")
async def map_to_sedici_format(state: dict) -> dict[str, Any]:
    """
    Paso 5 — Mapeo final al formato esperado por SEDICI.

    Aplica el crosswalk del repositorio origen al formato de metadatos
    de SEDICI sobre el CSV reconciliado (metadatos originales completos).

    Si el enriquecimiento está habilitado, verifica que ninguna fila haya perdido el título
    (`SEDICI_TITLE_MISSING`, spec 019, D14).
    """
    result = await _runner.run(
        csv_input_path=await asyncio.to_thread(_with_catalog_data, state),
        config_json_path=state["sedici_target_crosswalk_config"],
        csv_output_path=state["sedici_ready_csv_path"],
    )
    logger.info("[MapToSediciFormat] %s", result)
    if state.get("enrichment_enabled", False):
        return await asyncio.to_thread(_check_titles, state)
    return {}


def _with_catalog_data(state: dict) -> str:
    """
    Ruta del CSV que va al motor: el reconciliado o, si el catálogo completa alguna celda (`fill_from_catalog`),
    una copia junto a él.
    """
    path = state["reconciled_csv_path"]
    if not state.get("enrichment_enabled", False):
        return path
    mappings, _ = read_crosswalk_config(state["sedici_target_crosswalk_config"])
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    filled = fill_from_catalog(df, mappings)
    if filled.equals(df):
        return path
    filled_path = os.path.join(os.path.dirname(path), "reconciled_with_catalog.csv")
    filled.to_csv(filled_path, index=False)
    return filled_path


def _check_titles(state: dict) -> dict[str, Any]:
    """
    Error fatal si alguna fila del CSV de SEDICI no tiene título; `{}` si todas lo tienen.

    El `PreDedupSanitizer` ya apartó las filas sin título, así que acá todas tienen que tenerlo. El
    que completó el enriquecimiento es el que se puede perder: no está en la fuente.
    """
    path = state["sedici_ready_csv_path"]
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    titles = df[[column for column in df.columns if column.split("[")[0].strip() == "dc.title"]]
    # Sin ninguna columna `dc.title`, `all` da True en todas las filas
    missing = [position for position, lost in enumerate(titles.map(is_missing).all(axis=1), 1) if lost]
    if not missing:
        return {}
    message = (
        f"{len(missing)} de {len(df)} filas llegaron al CSV de SEDICI sin título (primeras: "
        f"{', '.join(map(str, missing[:MAX_SAMPLE_ROWS]))}). No se importa el lote. Revisá que el config hacia SEDICI "
        "mapee la columna del título."
    )
    logger.error("[MapToSediciFormat] %s", message)
    return report(build_error(
        "SEDICI_TITLE_MISSING", "MapToSediciFormat", message,
        path=path, config_path=state.get("sedici_target_crosswalk_config"),
        rows=len(df), missing=len(missing), sample_rows=missing[:MAX_SAMPLE_ROWS],
    ))
