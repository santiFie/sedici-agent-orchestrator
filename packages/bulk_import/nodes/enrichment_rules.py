"""
Reglas del enriquecimiento con AIRA (spec 019): qué se consulta de cada fila, qué se le puede escribir y
qué se le muestra al revisor.

Funciones puras, sin red ni archivos. Las usan los nodos de `enrichment_nodes.py` y, para armar
`pending_to_review.csv`, el `PreDedupSanitizer`. También el agente curador, para leer una respuesta.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Optional

from packages.bulk_import.nodes.dedup_input_rules import is_missing
from packages.clients.aira import ConfirmedMetadata, WorkCandidate, WorkMetadata, WorkRecord
from packages.csv_rules import ENRICHED_PREFIX, SUGGESTED_PREFIX

AUTHOR_SEPARATOR = " || "

# Datos que solo tiene el catálogo: el crosswalk de la fuente no los mapea y su LLM no los conoce (D12)
CATALOG_ONLY_COLUMNS = ("volume_issue", "pages", "publisher", "language")
_PAGE_RANGE = re.compile(r"\d\w*\s*[-–—]\s*\w*\d")
# Columnas genéricas que puede completar AIRA, en el orden en que las ve el revisor
ENRICHABLE_COLUMNS = (
    "title", "author", "date", "type", "citation", "doi", "isbn", "issn", *CATALOG_ONLY_COLUMNS, "description",
)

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


def _with_value(columns: Mapping[str, Any]) -> dict[str, str]:
    return {name: str(value).strip() for name, value in columns.items() if not is_missing(value)}


def _work_columns(work: WorkMetadata | WorkCandidate, document_type: Optional[str]) -> dict[str, Any]:
    """
    Columnas que tienen en común una obra confirmada y un candidato.

    Se omite el tipo `other`, que no dice cuál es, y el ISBN de una parte de un volumen.
    """
    document_type = "" if document_type == "other" else document_type
    return {
        "title": work.title,
        "author": AUTHOR_SEPARATOR.join(author.strip() for author in work.authors if not is_missing(author)),
        "date": work.year,
        "type": document_type,
        "citation": work.journal,
        "doi": work.doi,
        "isbn": None if is_part_of_volume(document_type) else work.isbn,
    }


def _page_range(pages: Optional[str]) -> Optional[str]:
    """
    El rango de páginas (`123-133`), o None si es un solo número.

    Un número solo suele ser el de artículo de una revista electrónica (`165`), y en `dc.format.extent` se
    leería como la cantidad de páginas.
    """
    return pages if pages and _PAGE_RANGE.search(pages) else None


def generic_columns(metadata: WorkMetadata) -> dict[str, str]:
    """
    Datos de una obra en las columnas del formato genérico, solo las que tienen valor.

    No incluye las materias (D13): son temas generales en inglés. El resumen, solo si la obra está en
    español: la columna genérica va a `dc.description.abstract[es]`.
    """
    volume_issue = (f"{label} {value}" for label, value in (("vol.", metadata.volume), ("no.", metadata.issue)) if value)
    extent = None if is_part_of_volume(metadata.document_type) else metadata.extent
    in_spanish = (metadata.language or "").lower().partition("-")[0] == "es"
    return _with_value({
        **_work_columns(metadata, metadata.document_type),
        "issn": metadata.issn,
        "volume_issue": ", ".join(volume_issue),
        "pages": _page_range(metadata.pages) or extent,
        "publisher": metadata.publisher,
        "language": metadata.language,
        "description": metadata.abstract if in_spanish else None,
    })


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


# ---------------------------------------------------------------------------
# Sugerencias para el revisor
# ---------------------------------------------------------------------------

# Tipos cuyos títulos, autores y años se repiten entre obras: en la medición de AIRA, 14 de las 20
# coincidencias de `/resolve` con este material eran otra ficha (D4)
_REPEATED_TITLES = re.compile(r"proyecto|informe|memoria|project|report")
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")
_MAX_ALTERNATIVES = 2


def suggestion_record(position: int, row: Mapping[str, Any]) -> Optional[WorkRecord]:
    """
    Lo que se le consulta a `/resolve` para una fila, o None si no se busca: no tiene título, o es de un tipo
    con títulos repetidos.
    """
    title = cell(row, "title")
    if not title or _REPEATED_TITLES.search(_fold(cell(row, "type"))):
        return None
    authors = (author.partition("::")[0].strip() for author in cell(row, "author").split("|"))
    year = _YEAR.search(cell(row, "date"))
    return WorkRecord(
        record_id=str(position), title=title, authors=tuple(author for author in authors if re.search(r"\w", author)),
        year=int(year.group()) if year else None,
    )


def _candidate_url(candidate: WorkCandidate) -> str:
    if candidate.doi:
        return f"https://doi.org/{candidate.doi}"
    if candidate.openalex_id:
        return f"https://openalex.org/{candidate.openalex_id.rsplit('/', 1)[-1]}"
    return ""


def candidate_columns(candidate: WorkCandidate) -> dict[str, str]:
    """Datos de una obra parecida en las columnas del formato genérico, y dónde comprobarla (`url`)."""
    return _with_value({**_work_columns(candidate, candidate.type), "url": _candidate_url(candidate)})


def _evidence(row: Mapping[str, Any], candidate: WorkCandidate) -> str:
    """En qué se parece el candidato a la fila. `sin dato`: la fila o el catálogo no lo tienen."""
    if candidate.author_match:
        author = "coincide un autor"
    elif cell(row, "author") and candidate.authors:
        author = "no coincide ningún autor"
    else:
        author = "autor: sin dato"
    if candidate.year_diff is None:
        year = "año: sin dato"
    else:
        year = f"años de diferencia: {candidate.year_diff}" if candidate.year_diff else "mismo año"
    return f"Título {candidate.title_score:.2f} · {author} · {year}".replace(".", ",", 1)


def _alternative(candidate: WorkCandidate) -> str:
    year = f" ({candidate.year})" if candidate.year else ""
    return f"{' '.join(candidate.title.split())}{year} {_candidate_url(candidate)}".strip()


def review_columns(
    row: Mapping[str, Any], result: Optional[Mapping[str, Any]], suggestion: Optional[Mapping[str, Any]],
) -> dict[str, str]:
    """
    Columnas de `pending_to_review.csv` con lo que AIRA encontró de una fila (D3), con o sin valor.

    El prefijo dice cuánto confiar en el dato: `enriquecido_*` se completó por DOI o ISBN; `sugerencia_*` es
    de una obra parecida y hay que comprobarlo.

    Args:
        result:     línea de `enrichment_results.jsonl`.
        suggestion: línea de `enrichment_suggestions.jsonl`; None si no se buscó.
    """
    completed = result["completed"] if result else {}
    candidates = [WorkCandidate.model_validate(item) for item in suggestion["candidates"]] if suggestion else []
    best = candidates[0] if candidates else None
    suggested = candidate_columns(best) if best else {}
    return {
        f"{ENRICHED_PREFIX}estado": result["status"] if result else "",
        **{f"{ENRICHED_PREFIX}{name}": completed.get(name, "") for name in ENRICHABLE_COLUMNS},
        f"{SUGGESTED_PREFIX}estado": suggestion["status"] if suggestion else "not_searched",
        **{f"{SUGGESTED_PREFIX}{name}": suggested.get(name, "") for name in (*ENRICHABLE_COLUMNS, "url")},
        f"{SUGGESTED_PREFIX}evidencia": _evidence(row, best) if best else "",
        f"{SUGGESTED_PREFIX}alternativas": " | ".join(_alternative(item) for item in candidates[1:1 + _MAX_ALTERNATIVES]),
    }
