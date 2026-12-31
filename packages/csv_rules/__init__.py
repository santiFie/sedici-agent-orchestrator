"""
Reglas de estructura de los CSV de entrada de una importación.

Las comparten el nodo `ValidateInputCSVs` del pipeline
(`packages/bulk_import/nodes/validation_node.py`) y la api de la plataforma, que valida los
archivos subidos antes de encolar el run (decisión N2 de la fase 2). Solo usan
la biblioteca estándar: la imagen de la api no lleva pandas ni `packages.bulk_import`.

El nodo sigue siendo la validación completa (lee el CSV entero, verifica que el
identificador sea único y genera uno sintético si falta). Acá van las reglas
que se pueden comprobar con el encabezado y la primera fila.
"""

from __future__ import annotations

import csv
import os
from collections.abc import Iterable

# Columnas candidatas para Título (búsqueda insensible a mayúsculas y minúsculas)
TITLE_EXACT_CANDIDATES = {
    "title",
    "dc.title",
    "titulo",
    "título",
    "item title",
    "item_title",
    "document title",
    "document_title",
    "article title",
    "article_title",
}
TITLE_PREFIX_CANDIDATES = ("dc.title", "dcterms.title")

# Columnas candidatas para DOI
DOI_EXACT_CANDIDATES = {
    "doi",
    "item doi",
    "item_doi",
    "dc.identifier.doi",
    "article doi",
    "article_doi",
    "document doi",
    "document_doi",
}
DOI_PREFIX_CANDIDATES = ("dc.identifier.doi",)

# Columnas candidatas para Identificador (ID)
ID_EXACT_CANDIDATES = {
    "id",
    "handle",
    "uri",
    "url",
    "pmid",
    "dc.identifier.uri",
    "sedici.identifier.other",
    "identifier",
    "item id",
    "item_id",
    "document id",
    "document_id",
}
ID_PREFIX_CANDIDATES = ("dc.identifier.uri", "sedici.identifier.other")

# Columnas que el pipeline agrega a `pending_to_review.csv` para el revisor (spec 019, D3). No son datos de la
# obra: si el archivo se vuelve a importar, `ValidateInputCSVs` las descarta.
ENRICHED_PREFIX = "enriquecido_"  # lo que completó `/enrich`, por DOI o ISBN
SUGGESTED_PREFIX = "sugerencia_"  # obra parecida que encontró `/resolve`: puede ser otra
ROW_KEY_COLUMN = "dedup_row_id"
QUARANTINE_REASON_COLUMN = "quarantine_reason"

SEDICI_TITLE_HINT = "'dc.title', 'dc.title[...]', 'title'"
SEDICI_ID_HINT = "'dc.identifier.uri', 'dc.identifier.uri[]', 'sedici.identifier.other'"


def find_matching_column(
    columns: Iterable[str],
    exact_candidates: set[str],
    prefix_candidates: tuple[str, ...] = (),
) -> str | None:
    """Busca la primera columna que coincida de forma exacta o por prefijo (case-insensitive)."""
    for col in columns:
        col_clean = str(col).strip().lower()
        if col_clean in exact_candidates:
            return col
        if prefix_candidates and any(col_clean.startswith(p) for p in prefix_candidates):
            return col
    return None


def is_review_column(column: str) -> bool:
    """La columna la agregó el pipeline para el revisor, no viene de la fuente."""
    name = str(column).strip().lower()
    return name in {ROW_KEY_COLUMN, QUARANTINE_REASON_COLUMN} or name.startswith((ENRICHED_PREFIX, SUGGESTED_PREFIX))


def has_sedici_title(columns: Iterable[str]) -> bool:
    """La exportación de SEDICI tiene alguna columna de título."""
    return any(
        c in {"dc.title", "title"} or c.startswith("dc.title[") or c.startswith("dc.title.")
        for c in (str(col).strip().lower() for col in columns)
    )


def has_sedici_id(columns: Iterable[str]) -> bool:
    """La exportación de SEDICI tiene alguna columna de identificador."""
    return any(
        c in {"dc.identifier.uri", "dc.identifier.uri[]", "sedici.identifier.other"}
        or c.startswith("dc.identifier.uri")
        or c.startswith("sedici.identifier.other")
        for c in (str(col).strip().lower() for col in columns)
    )


def _read_head(path: str, label: str) -> tuple[list[str], bool] | str:
    """Encabezado y si hay al menos una fila de datos, o un mensaje de error."""
    if not os.path.isfile(path):
        return f"El archivo {label} no existe."
    if os.path.getsize(path) == 0:
        return f"El archivo {label} está vacío (0 bytes)."
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            header = next(reader, [])
            has_rows = any(any(cell.strip() for cell in row) for row in reader)
    except (UnicodeDecodeError, csv.Error) as exc:
        return f"No se pudo leer el archivo {label} como CSV UTF-8: {exc}"
    if not header or not any(col.strip() for col in header):
        return f"El archivo {label} no tiene encabezado."
    if not has_rows:
        return f"El archivo {label} no contiene filas de datos."
    return header, has_rows


def check_source_csv(path: str, label: str = "de origen") -> list[str]:
    """Errores del CSV de origen: legible, con filas y con columna de título o de DOI."""
    head = _read_head(path, label)
    if isinstance(head, str):
        return [head]
    columns, _ = head
    has_title = find_matching_column(columns, TITLE_EXACT_CANDIDATES, TITLE_PREFIX_CANDIDATES) is not None
    has_doi = find_matching_column(columns, DOI_EXACT_CANDIDATES, DOI_PREFIX_CANDIDATES) is not None
    if not has_title and not has_doi:
        return [f"El archivo {label} no contiene columna de título ni de DOI. Columnas encontradas: {columns}"]
    return []


def check_repository_csv(path: str, label: str = "exportado de SEDICI") -> list[str]:
    """Errores de la exportación de SEDICI: legible, con filas, título e identificador SEDICI."""
    head = _read_head(path, label)
    if isinstance(head, str):
        return [head]
    columns, _ = head
    errors: list[str] = []
    if not has_sedici_title(columns):
        errors.append(
            f"El archivo {label} no contiene ninguna columna de título SEDICI ({SEDICI_TITLE_HINT}). "
            f"Columnas encontradas: {columns}"
        )
    if not has_sedici_id(columns):
        errors.append(
            f"El archivo {label} no contiene ninguna columna de identificador SEDICI ({SEDICI_ID_HINT}). "
            f"Columnas encontradas: {columns}"
        )
    return errors
