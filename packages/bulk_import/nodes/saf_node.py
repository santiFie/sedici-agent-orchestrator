"""
Nodo GenerateSafToImport — Paso 8 del pipeline.

Genera el Simple Archive Format (SAF) que importa DSpace a partir del CSV listo para SEDICI.
La generación está en `packages.transforms.saf`; acá solo se leen las rutas del estado.
"""

from __future__ import annotations

from typing import Any

from langsmith import traceable

from packages.transforms.saf import write_saf


@traceable(name="GenerateSafToImport", run_type="chain")
def generate_saf_to_import(state: dict) -> dict[str, Any]:
    """
    Paso 8 — Generación del SAF a importar.

    Entrada:  state["sedici_ready_csv_path"] — CSV en formato SEDICI, ya corregido
    Salida:   carpeta state["saf_output_path"], con un `item_NNN` por fila

    Un `SafGenerationError` escapa del nodo: su clasificador (`classify_saf`) lo traduce a
    `SAF_GENERATION_FAILED` y el subgrafo termina antes de tocar DSpace.
    """
    write_saf(state["sedici_ready_csv_path"], state["saf_output_path"])
    return {}
