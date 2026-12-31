"""
Reglas del enriquecimiento con AIRA (spec 019): qué se consulta de cada fila y qué se le puede escribir.

Funciones puras, sin red ni archivos. Las usan los nodos de `enrichment_nodes.py`.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Optional

from packages.bulk_import.nodes.dedup_input_rules import is_missing
from packages.clients.aira import ConfirmedMetadata, WorkMetadata, WorkRecord

AUTHOR_SEPARATOR = " || "

# Tipos de obras que son parte de un volumen: su ISBN es el del volumen, no el de la obra (D15)
_PART_OF_VOLUME = re.compile(
    r"chapter|capitulo|section|seccion|conference|conferencia|ponencia|inproceedings|incollection|abstract|resumen",
)

# Con 107 libros de Crossref consultados por ISBN, 0,6 descarta 4 y no acepta ninguno de los 11.342 pares
# de libros distintos ni los 5 volúmenes que devolvieron los capítulos y ponencias de SEDICI (31/12/2026)
_SAME_TITLE_THRESHOLD = 0.6
_TITLE_END = re.compile(r"[:(\n]|\s[-–—]\s|\.\s")
_IGNORED_WORDS = frozenset(
    "el la los las un una unos unas de del al a en y e o u con por para "  # español
    "the of an and in on to for "                                          # inglés
    "o os as um uma do da dos das em "                                     # portugués
    "le les des du et der die das und von im".split()                      # francés y alemán
)


def cell(row: Mapping[str, Any], column: str) -> str:
    """Valor de la celda sin espacios alrededor; vacío si falta o es un marcador (`nan`, `none`, `null`)."""
    value = row.get(column)
    return "" if is_missing(value) else str(value).strip()


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def is_part_of_volume(document_type: Optional[str]) -> bool:
    """True para un capítulo, una ponencia o un resumen."""
    return bool(_PART_OF_VOLUME.search(_fold(document_type or "")))


def _title_words(title: str) -> frozenset[str]:
    words = re.findall(r"\w+", _fold(title))
    return frozenset(word for word in words if word not in _IGNORED_WORDS) or frozenset(words)


def is_same_title(title: str, other: str) -> bool:
    """
    True si los títulos comparten la mayoría de sus palabras, con o sin el subtítulo.

    Los catálogos agregan u omiten el subtítulo y los artículos: se compara cada título completo y
    recortado, y vale la mejor coincidencia (palabras compartidas sobre el total).
    """
    def forms(text: str) -> tuple[frozenset[str], ...]:
        return _title_words(text), _title_words(_TITLE_END.split(text.strip())[0])

    return any(
        a and b and len(a & b) / len(a | b) >= _SAME_TITLE_THRESHOLD for a in forms(title) for b in forms(other)
    )


def lookup_record(position: int, row: Mapping[str, Any]) -> WorkRecord:
    """Lo que se le consulta a `/enrich` para una fila. Sin DOI ni ISBN utilizables, no se consulta."""
    return WorkRecord(
        record_id=str(position),
        title=cell(row, "title"),
        doi=cell(row, "doi"),
        isbn="" if is_part_of_volume(cell(row, "type")) else cell(row, "isbn"),
    )


def generic_columns(metadata: WorkMetadata) -> dict[str, str]:
    """
    Datos de una obra en las columnas del formato genérico, solo las que tienen valor.

    No incluye las materias (D13): son temas generales en inglés. Tampoco el tipo `other`, que no dice
    cuál es, ni el ISBN de una parte de un volumen.
    """
    document_type = "" if metadata.document_type == "other" else metadata.document_type
    columns = {
        "title": metadata.title,
        "author": AUTHOR_SEPARATOR.join(author.strip() for author in metadata.authors if not is_missing(author)),
        "date": metadata.year,
        "type": document_type,
        "citation": metadata.journal,
        "doi": metadata.doi,
        "issn": metadata.issn,
        "isbn": None if is_part_of_volume(document_type) else metadata.isbn,
    }
    return {name: str(value).strip() for name, value in columns.items() if not is_missing(value)}


def is_other_work(row: Mapping[str, Any], result: ConfirmedMetadata) -> bool:
    """
    True si el ISBN llevó a una obra con otro título: casi siempre, el volumen que contiene a la buscada.

    Con el DOI no se compara, porque el catálogo puede tener el título en otro idioma.
    """
    if result.identifier != "isbn" or result.metadata is None:
        return False
    title = cell(row, "title")
    return bool(title) and not is_same_title(title, result.metadata.title)


def missing_columns(row: Mapping[str, Any], columns: Mapping[str, str]) -> dict[str, str]:
    """Los datos que la fila no tiene. Una celda con valor nunca se reemplaza."""
    return {name: value for name, value in columns.items() if not cell(row, name)}
