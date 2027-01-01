"""
CSV reales en formato SEDICI con los que se compara el generador de SAF (spec 021, D8).

Salen de `tests/data/crosswalk_dedup/`. De cada uno se quitan las columnas que cambian a propósito:
las que caen en un defecto que corrigió la spec y las que no tienen elemento (`id`, `collection`).
"""

from __future__ import annotations

import csv
import hashlib
import re
from pathlib import Path

DATA_DIR = Path(__file__).parents[2] / "data" / "crosswalk_dedup"

# Columnas sin elemento: no identifican ningún metadato
_WITHOUT_ELEMENT = r"[^.]*$"

# CSV → expresión de las columnas que se quitan
REAL_CSVS: dict[str, str] = {
    "repository/sedici_input.csv": _WITHOUT_ELEMENT,
    # `dcterms.*` y `sedici2003.*` se escribían también en `dc` y en `sedici`
    "repository/sedici_sample.csv": rf"dcterms\.|sedici2003\.|{_WITHOUT_ELEMENT}",
    # `files` nombra PDFs de otra máquina, y `sedici.description.fulltext` pasaba de `true` a `True`
    "dedup_benchmarks/result-14531-Romero.csv": rf"sedici\.description\.fulltext|{_WITHOUT_ELEMENT}",
}


def write_subset(name: str, destination: Path) -> Path:
    """Escribe en `destination` el CSV real `name` sin las columnas que se quitan."""
    with open(DATA_DIR / name, encoding="utf-8-sig", newline="") as source:
        rows = list(csv.reader(source))
    keep = [index for index, column in enumerate(rows[0]) if not re.match(REAL_CSVS[name], column)]
    with open(destination, "w", encoding="utf-8", newline="") as target:
        # Hay filas más cortas que el encabezado: se dejan cortas, como en el original
        csv.writer(target).writerows([row[index] for index in keep if index < len(row)] for row in rows)
    return destination


def package_hashes(package: Path) -> dict[str, str]:
    """Ruta relativa de cada archivo del paquete → SHA-256 de su contenido."""
    return {
        path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(package.rglob("*")) if path.is_file()
    }
