"""
Lectura de un CSV como texto.

Cada celda queda como está escrita. `pandas.read_csv` convierte tipos, borra textos como `NA`, corta
en un carácter NUL y, si todas las filas tienen una celda de más, descarta la primera columna.
"""

from __future__ import annotations

import csv
from pathlib import Path

from packages.transforms.errors import CsvReadError


def read_csv_text(path: str | Path) -> tuple[list[str], list[list[str]]]:
    """
    Devuelve el encabezado y las filas de un CSV en UTF-8, con o sin BOM.

    Las líneas en blanco no cuentan, y una fila más corta que el encabezado se completa con "".
    Puede no haber filas.

    Raises:
        CsvReadError: el archivo no existe, está vacío, no se puede leer o tiene una fila con más
            celdas que el encabezado.
    """
    try:
        # Sin newline="": un salto de línea dentro de una celda queda siempre como "\n"
        with open(path, encoding="utf-8-sig") as file:
            reader = csv.reader(file)
            lines = [(reader.line_num, row) for row in reader if not _is_blank_line(row)]
    except FileNotFoundError as exc:
        raise CsvReadError(str(path), f"No existe el CSV '{path}'.") from exc
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CsvReadError(str(path), f"No se pudo leer el CSV '{path}': {exc}") from exc
    if not lines:
        raise CsvReadError(str(path), f"El CSV '{path}' está vacío: no tiene registros.")

    header = lines[0][1]
    rows = []
    for number, (line, row) in enumerate(lines[1:], start=1):
        if len(row) > len(header):
            raise CsvReadError(
                str(path),
                f"La fila {number} del CSV '{path}' (línea {line}) tiene {len(row)} celdas y el encabezado, "
                f"{len(header)}.",
            )
        rows.append(row + [""] * (len(header) - len(row)))
    return header, rows


def _is_blank_line(row: list[str]) -> bool:
    """Línea vacía o con solo espacios. Una celda vacía entre comillas (`""`) sí es una fila."""
    return not row or (len(row) == 1 and row[0].isspace())
