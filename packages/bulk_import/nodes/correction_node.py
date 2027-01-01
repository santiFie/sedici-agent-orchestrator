"""
Nodo MetadataCorrections — Paso 6 del pipeline.

Lee el CSV en formato SEDICI y aplica correcciones programáticas
específicas según el repositorio origen (source_name).
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd
from langsmith import traceable

from packages.transforms.csv_text import read_csv_text
from packages.transforms.metadata_corrections import get_corrector

logger = logging.getLogger(__name__)


@traceable(name="MetadataCorrections", run_type="chain")
def metadata_corrections(state: dict) -> dict[str, Any]:
    """
    Paso 6 — Corrección programática de metadatos.

    Lee el CSV en formato SEDICI generado por el Paso 5 (sedici_ready_csv_path)
    y aplica un conjunto de correcciones específicas según el repositorio origen
    (source_name), devolviendo el mismo archivo corregido en su lugar.

    Correcciones genéricas (todos los repositorios):
      - Normalización de separadores a ||
      - Normalización de dc.language a códigos de dos letras (es, en, pt)

    Correcciones específicas de SCOPUS:
      - Generación de mods.originInfo.place[es] desde autores_unlp_nombre
      - Filtrado de autores: si hay más de 30, conservar solo los de la UNLP

    Entrada:  state["sedici_ready_csv_path"]  — CSV en formato SEDICI (Paso 5)
    Salida:   mismo archivo sobreescrito con las correcciones aplicadas

    Un CSV que no se puede leer, o con una fila de más celdas que el encabezado, lanza `CsvReadError`:
    `classify_artifact` lo traduce a `CSV_UNREADABLE` y el subgrafo termina.
    """
    csv_path = state["sedici_ready_csv_path"]
    source_name = state.get("source_name", "")

    header, rows = read_csv_text(csv_path)
    names = _unique_names(header)
    df = pd.DataFrame(rows, columns=names, dtype=str)
    df_corrected = get_corrector(source_name).correct(df)

    df_corrected.rename(columns=dict(zip(names, header))).to_csv(csv_path, index=False)
    logger.info("[MetadataCorrections] Correcciones aplicadas sobre '%s'", csv_path)
    return {}


def _unique_names(header: list[str]) -> list[str]:
    """Nombres sin repetir para el DataFrame: dos columnas pueden ser el mismo metadato."""
    names: list[str] = []
    for column in header:
        name, number = column, 1
        while name in names or (name != column and name in header):
            name, number = f"{column}.{number}", number + 1
        names.append(name)
    return names
