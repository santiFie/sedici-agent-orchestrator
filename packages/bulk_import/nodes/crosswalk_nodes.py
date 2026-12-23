"""
Nodos de Crosswalk — Pasos 2a, 2b y 5 del pipeline.

Encapsula los tres nodos que ejecutan un crosswalk sobre CSVs:
  - map_source_to_generic:  CSV origen → formato genérico (Paso 2a)
  - map_sedici_to_generic:  CSV SEDICI → formato genérico (Paso 2b)
  - map_to_sedici_format:   CSV reconciliado → formato SEDICI (Paso 5)

La lógica de invocación a la API REST del backend está encapsulada en
`CrosswalkRunner`, un servicio sin estado que puede testearse de forma
independiente al grafo LangGraph.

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

from langsmith import traceable

from packages.bulk_import.clients.crosswalk_client import CrosswalkClient
from packages.bulk_import.clients.job_record import JobRecordStore
from packages.bulk_import.nodes.crosswalk_base.helpers import (
    build_value_joiner,
    multi_value_source_columns,
    read_crosswalk_config,
    save_crosswalk_config_json,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Servicio de crosswalk (lógica pura, sin dependencia del State de LangGraph)
# ---------------------------------------------------------------------------

class CrosswalkRunner:
    """
    Servicio sin estado que ejecuta un crosswalk via la API REST del backend.

    Desacopla la lógica de invocación al cliente HTTP de los nodos del grafo,
    lo que permite testear el crosswalk de forma independiente.
    """

    async def run(self, csv_input_path: str, config_json_path: str, csv_output_path: str) -> str:
        """
        Aplica el crosswalk definido en config_json_path al CSV de entrada
        via la API REST del backend, y guarda el resultado en csv_output_path.

        Args:
            csv_input_path:  Path al CSV fuente a transformar.
            config_json_path: Path al JSON de configuración del crosswalk.
            csv_output_path: Path donde se escribirá el CSV resultado.

        Returns:
            Mensaje de éxito con la ruta del archivo guardado.

        Raises:
            CrosswalkApiError: Si la API retorna un error o el job falla.
            httpx.HTTPError: Si no se puede conectar con el servicio o vence un timeout.

        El job queda registrado junto a `csv_output_path`: si el nodo vuelve a correr con las mismas
        entradas, lo retoma en lugar de reenviarlo (H7).

        Las excepciones se propagan sin envolver (D7 de H4): así la `RetryPolicy`
        reconoce las transitorias y el `error_handler` las clasifica por tipo.
        """
        client = CrosswalkClient()
        try:
            result_bytes = await client.run_crosswalk(
                csv_path=csv_input_path,
                config_path=config_json_path,
                job_store=JobRecordStore.for_output(csv_output_path),
            )
        finally:
            await client.aclose()
        await asyncio.to_thread(self._write_output, result_bytes, csv_output_path)
        return f"Éxito: Mapeo realizado correctamente. Archivo guardado en '{csv_output_path}'"

    @staticmethod
    def _write_output(content: bytes, output_path: str) -> None:
        """Escribe los bytes del resultado en el path de salida."""
        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        with open(output_path, "wb") as fh:
            fh.write(content)


# Instancia compartida del runner (sin estado, segura para reusar)
_runner = CrosswalkRunner()


# ---------------------------------------------------------------------------
# Helpers públicos (re-exportados desde pipeline_nodes para compatibilidad)
# ---------------------------------------------------------------------------

async def _run_crosswalk(csv_input_path: str, config_json_path: str, csv_output_path: str) -> str:
    """
    Función helper de compatibilidad. Delega en CrosswalkRunner.run().

    Mantenida para no romper imports en tests y graph.py.
    """
    return await _runner.run(csv_input_path, config_json_path, csv_output_path)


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
    """
    result = await _runner.run(
        csv_input_path=state["reconciled_csv_path"],
        config_json_path=state["sedici_target_crosswalk_config"],
        csv_output_path=state["sedici_ready_csv_path"],
    )
    logger.info("[MapToSediciFormat] %s", result)
    return {}
