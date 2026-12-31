"""
Nodo PreDedupSanitizer: capa preventiva determinista antes de la deduplicación (0 tokens).

Garantiza que los dos CSV que se envían al Deduplicador pasan su validación
(`packages/bulk_import/nodes/dedup_input_rules.py`) sin inventar metadatos. Trabaja con tres
archivos con roles separados:

  - **Fuente saneada** (`sanitized_source_csv_path`): copia del CSV fuente (o del
    curado) sin las filas en cuarentena y con una columna de clave de fila
    (`dedup_row_id_column`). Es la que reconcilia `MetadataReconciliation`, que
    borra la columna de clave antes de exportar. El CSV original no se escribe.
  - **Genérico** (`generic_source_csv_path`): sin las filas en cuarentena, con
    `id` = clave de fila y con las correcciones verdaderas (fecha inequívoca,
    tipo inferido con evidencia). Esas correcciones se registran en
    `applied_corrections` y la reconciliación las aplica a los metadatos. Se escribe en un
    archivo aparte (`<genérico>_sanitized.csv`) y el estado pasa a apuntar a él: así el
    nodo se puede repetir desde el mismo checkpoint, porque sus entradas no cambian (H7).
  - **Copias para el Deduplicador** (`dedup_source_csv_path`,
    `dedup_sedici_csv_path`): solo las columnas que usa el servicio, sin
    separadores de línea dentro de las celdas y con las celdas truncadas. Solo
    la copia de SEDICI, que nunca se importa, lleva placeholders.

Las filas a importar que no tienen título, autor válido, fecha o tipo van a
cuarentena (`pending_to_review.csv`): no se les inventan valores. Si el lote se enriqueció, cada una
lleva lo que se completó (`enriquecido_*`) y la obra parecida que se encontró (`sugerencia_*`).

`corrected_row`, `quarantine_reasons` y `common_missing_column` deciden qué filas se apartan. También las
usa `SuggestMatches` (`enrichment_nodes.py`), que busca sugerencias para esas mismas filas.

Errores (H4):
  - El CSV genérico o el fuente no se pueden leer → `SANITIZER_INPUT_UNREADABLE`.
  - Faltan `title`, `author` o `date`, o todo el lote cae en cuarentena por la
    misma columna → `SANITIZER_SCHEMA_INCOMPLETE` (es un problema del config de crosswalk).
  - Las copias todavía no pasan la validación del backend → `SANITIZER_PREFLIGHT_FAILED`.
  - Todo el lote en cuarentena por motivos distintos → finalización `empty_batch` (D4).
  - El genérico y la fuente no tienen la misma cantidad de filas → excepción sin capturar
    (`SourceMisalignedError`, nivel 3): es un bug de un nodo anterior, no un problema de los datos.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Mapping, Optional, Sequence

import pandas as pd
from langsmith import traceable

from packages.bulk_import.errors.profiles import phase_of
from packages.bulk_import.errors.report import build_error, report
from packages.bulk_import.nodes.dedup_input_rules import (
    DEDUP_COLUMNS,
    clean_cell,
    has_valid_author,
    is_blank,
    is_missing,
    summarize,
    validate_file,
)
from packages.bulk_import.nodes.enrichment_rules import review_columns
from packages.bulk_import.nodes.termination_node import build_termination
from packages.bulk_import.utils.row_results import RowResults, RowResultStore, fingerprint_of
from packages.csv_rules import ENRICHED_PREFIX, QUARANTINE_REASON_COLUMN, ROW_KEY_COLUMN, SUGGESTED_PREFIX

logger = logging.getLogger(__name__)

_NODE = "PreDedupSanitizer"
_STAGE = "pre_dedup_sanitizer"

# Columnas obligatorias que el sanitizer no puede crear: si faltan, el config de crosswalk está incompleto
_REQUIRED_COLUMNS = ("title", "author", "date")
# Columnas obligatorias que se crean vacías si faltan (`id` con claves, `type` por inferencia)
_CREATABLE_COLUMNS = ("id", "type")

_SANITIZED_SUFFIX = "_sanitized"

# ---------------------------------------------------------------------------
# Fechas
# ---------------------------------------------------------------------------

# Diccionario canónico de meses (inglés y español) → ordinal de dos dígitos
MONTH_MAP = {
    # Inglés
    "january": "01", "jan": "01",
    "february": "02", "feb": "02",
    "march": "03", "mar": "03",
    "april": "04", "apr": "04",
    "may": "05",
    "june": "06", "jun": "06",
    "july": "07", "jul": "07",
    "august": "08", "aug": "08",
    "september": "09", "sep": "09", "sept": "09",
    "october": "10", "oct": "10",
    "november": "11", "nov": "11",
    "december": "12", "dec": "12",
    # Español
    "enero": "01", "ene": "01",
    "febrero": "02",
    "marzo": "03",
    "abril": "04", "abr": "04",
    "mayo": "05",
    "junio": "06",
    "julio": "07",
    "agosto": "08", "ago": "08",
    "septiembre": "09", "setiembre": "09", "set": "09",
    "octubre": "10",
    "noviembre": "11",
    "diciembre": "12", "dic": "12",
}

# Valores que dicen "no hay fecha". El backend los acepta, pero no son una fecha.
NO_DATE_MARKERS = frozenset({
    "-", "--", "?", "s/f", "s.f.", "s.f", "s. f.", "sf", "n.d.", "n.d", "n. d.", "nd",
    "sin fecha", "nan", "none", "null",
})

_YEAR = r"(?P<year>1[89]\d\d|20\d\d)"
_MONTH = "(?:" + "|".join(sorted((re.escape(m) for m in MONTH_MAP), key=len, reverse=True)) + ")"
_YEAR_ANYWHERE = re.compile(r"\b(1[89]\d\d|20\d\d)\b")
_CANONICAL_DATE = re.compile(r"\d{4}(-\d{2}(-\d{2})?)?")
_BARE_YEAR = re.compile(r"[\[(\s]*" + _YEAR + r"[\])\s.]*")
# Formas inequívocas de mes + año, sin otras palabras ("Mar del Plata, 2010" no entra)
_MONTH_YEAR_FORMS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    _YEAR + r"\s*[-/,]?\s*(?P<month>" + _MONTH + r")\.?",                                   # 2021-May, 1999, June
    r"(?P<month>" + _MONTH + r")\.?\s*[-/,]?\s*" + _YEAR + r"\.?",                          # June 1999, May-2021
    r"\d{1,2}\s*(?:de\s+)?(?P<month>" + _MONTH + r")\.?\s*,?\s*(?:de\s+)?" + _YEAR + r"\.?",  # 25 June 1999, 5 de mayo de 2020
    r"(?P<month>" + _MONTH + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+" + _YEAR + r"\.?",       # June 25, 1999
))
# Rango de meses con año: se conserva el año ("June-July 1999", "ene.-mar. 2026")
_MONTH_RANGE_FORMS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    _MONTH + r"\.?\s*[-/–]\s*" + _MONTH + r"\.?\s*,?\s*" + _YEAR + r"\.?",
    _YEAR + r"\s*,?\s*" + _MONTH + r"\.?\s*[-/–]\s*" + _MONTH + r"\.?",
))


def is_no_date(value: Any) -> bool:
    """True si la celda no tiene fecha: vacía o con un marcador como `-` o `s/f`."""
    return is_blank(value) or str(value).strip().lower() in NO_DATE_MARKERS


def clean_date_value(raw_val: Any) -> tuple[str, bool]:
    """
    Normaliza una fecha solo cuando la interpretación es inequívoca.

    - Ya canónica (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`) → intacta (salvo espacios).
    - Sin fecha (`-`, `s/f`, `n.d.`...) → vacía: la fila va a cuarentena.
    - Año con puntuación o corchetes (`1999.`, `[1999]`) → `YYYY`.
    - Mes y año sin otras palabras (`2021-May`, `Junio 2004`) → `YYYY-MM`.
    - Rango de meses (`June-July 1999`, `ene.-mar. 2026`) → `YYYY`.
    - Cualquier otra cosa (rangos de años, "Mar del Plata, 2010") → intacta: el
      backend la acepta y no hay una única interpretación.

    Returns:
        Tupla (valor_limpio, modificado).
    """
    if raw_val is None or (not isinstance(raw_val, str) and pd.isna(raw_val)):
        return "", False

    val_orig = str(raw_val)
    val_str = val_orig.strip()
    if not val_str:
        return "", False
    if val_str.lower() in NO_DATE_MARKERS:
        return "", True
    if _CANONICAL_DATE.fullmatch(val_str):
        return val_str, val_str != val_orig

    bare = _BARE_YEAR.fullmatch(val_str)
    if bare:
        return bare.group("year"), True

    for form in _MONTH_RANGE_FORMS:
        match = form.fullmatch(val_str)
        if match:
            return match.group("year"), True

    for form in _MONTH_YEAR_FORMS:
        match = form.fullmatch(val_str)
        if match:
            return f"{match.group('year')}-{MONTH_MAP[match.group('month').lower()]}", True

    return val_str, val_str != val_orig


def infer_missing_date(row: Mapping[str, Any]) -> tuple[str, bool]:
    """
    Fecha para una fila sin fecha: el año que aparece en `citation`, si hay uno solo.

    No se infiere desde `title` ni `description`: el año de un título casi nunca
    es el de publicación ("La crisis de 1930").
    """
    citation = row.get("citation")
    if is_missing(citation):
        return "", False
    years = set(_YEAR_ANYWHERE.findall(str(citation)))
    if len(years) == 1:
        return years.pop(), True
    return "", False


# ---------------------------------------------------------------------------
# Tipo documental
# ---------------------------------------------------------------------------

# Volumen(número) de una cita de revista: "121(14)", "12 (3)"
_VOLUME_ISSUE = re.compile(r"\b\d+\s*\(\s*\d+[^)]*\)")
_JOURNAL_WORDS = re.compile(r"\b(?:vol(?:ume|umen)?|journal|revista)\b", re.IGNORECASE)
_SERIES_WORDS = re.compile(r"\b(?:lecture notes|proceedings|series|serie)\b", re.IGNORECASE)
_THESIS_WORDS = ("tesis doctoral", "tesis de maestria", "tesis de maestría", "tesis de grado",
                 "master thesis", "doctoral thesis")


def infer_missing_type(row: Mapping[str, Any]) -> tuple[str, bool]:
    """
    Infiere el tipo documental solo con evidencia clara.

    - Cita con volumen(número) o con las palabras `vol`, `journal` o `revista` → `Articulo`.
    - ISBN → `Libro`.
    - ISSN sin ISBN y sin indicios de serie (`lecture notes`, `proceedings`) → `Articulo`.
    - Título de tesis → `Tesis`.

    Returns:
        Tupla (tipo, inferido). Si ya había tipo, lo devuelve sin cambios.
    """
    raw_type = row.get("type")
    if not is_missing(raw_type):
        return str(raw_type).strip(), False

    citation = "" if is_missing(row.get("citation")) else str(row.get("citation"))
    title = "" if is_missing(row.get("title")) else str(row.get("title"))
    has_issn = not is_missing(row.get("issn"))
    has_isbn = not is_missing(row.get("isbn"))

    if citation and (_VOLUME_ISSUE.search(citation) or _JOURNAL_WORDS.search(citation)):
        return "Articulo", True
    if has_isbn:
        return "Libro", True
    if has_issn and not _SERIES_WORDS.search(f"{citation} {title}"):
        return "Articulo", True
    if any(word in title.lower() for word in _THESIS_WORDS):
        return "Tesis", True
    return "", False


# ---------------------------------------------------------------------------
# Claves de fila, cuarentena y escritura
# ---------------------------------------------------------------------------

def assign_row_keys(ids: pd.Series, prefix: str = "item") -> list[str]:
    """
    Una clave única por fila: el `id` si está presente y no se repite; si no, `<prefix>_<n>`.

    Las claves sintéticas no chocan con los `id` que se conservan.
    """
    stripped = ["" if is_missing(value) else str(value).strip() for value in ids]
    counts: dict[str, int] = {}
    for value in stripped:
        if value:
            counts[value] = counts.get(value, 0) + 1
    keys = [value if value and counts[value] == 1 else "" for value in stripped]
    used = {key for key in keys if key}
    for position, key in enumerate(keys):
        if key:
            continue
        candidate = f"{prefix}_{position + 1}"
        suffix = 2
        while candidate in used:
            candidate = f"{prefix}_{position + 1}_{suffix}"
            suffix += 1
        keys[position] = candidate
        used.add(candidate)
    return keys


_REASON_TEXT = {
    "title": "Sin título",
    "author": "Sin autor válido",
    "date": "Sin fecha",
    "type": "Sin tipo documental",
}


def quarantine_reasons(row: Mapping[str, Any]) -> list[str]:
    """Columnas por las que una fila a importar no puede seguir, en orden fijo."""
    reasons: list[str] = []
    if is_missing(row.get("title")):
        reasons.append("title")
    if is_missing(row.get("author")) or not has_valid_author(row.get("author")):
        reasons.append("author")
    if is_no_date(row.get("date")):
        reasons.append("date")
    if is_missing(row.get("type")):
        reasons.append("type")
    return reasons


def common_missing_column(reasons: Sequence[Sequence[str]]) -> Optional[str]:
    """
    Columna que les falta a todas las filas del lote, si hay alguna.

    No es un problema de los datos sino del config de crosswalk: el lote entero se corta.
    """
    return next((column for column in _REASON_TEXT if reasons and all(column in row for row in reasons)), None)


def corrected_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    La fila con la fecha normalizada o tomada de la cita, y el tipo inferido, si hay evidencia clara.

    Returns:
        Tupla (fila corregida, correcciones: `column`, `original`, `cleaned` y `kind`).
    """
    fixed, corrections = dict(row), []

    cleaned, modified = clean_date_value(row.get("date"))
    kind = "normalized"
    if not cleaned:
        inferred, was_inferred = infer_missing_date(row)
        if was_inferred:
            cleaned, modified, kind = inferred, True, "inferred"
    if modified:
        fixed["date"] = cleaned
        if cleaned:
            corrections.append(
                {"column": "date", "original": str(row.get("date", "")), "cleaned": cleaned, "kind": kind},
            )

    document_type, was_inferred = infer_missing_type(row)
    if was_inferred:
        fixed["type"] = document_type
        corrections.append(
            {"column": "type", "original": str(row.get("type", "")), "cleaned": document_type, "kind": "inferred"},
        )
    return fixed, corrections


class SourceMisalignedError(RuntimeError):
    """
    El CSV genérico y el CSV fuente no tienen la misma cantidad de filas.

    No es un error del catálogo: un CSV roto lo corta `ValidateInputCSVs` y el crosswalk no filtra
    filas (`required=False`), así que solo pasa si un nodo intermedio tiene un bug (D17 de H6).
    """


def read_csv(path: str) -> pd.DataFrame:
    """El CSV como texto. Un `NA` o un `null` de la fuente no se convierten en celdas vacías."""
    return pd.read_csv(path, dtype=str, keep_default_na=False, index_col=False)


def _workspace(state: Mapping[str, Any], csv_path: str) -> str:
    return state.get("workspace_dir") or os.path.dirname(csv_path) or "."


def _output_path(state: Mapping[str, Any], key: str, workspace: str, filename: str) -> str:
    return state.get(key) or os.path.join(workspace, filename)


def _sanitized_generic_path(generic_path: str, workspace: str) -> str:
    """
    Dónde escribir el genérico saneado: nunca es el archivo de entrada.

    Un segundo lote en el mismo thread entra con la ruta que dejó el primero (`..._sanitized.csv`):
    en ese caso se quita el sufijo, y los dos nombres se alternan.
    """
    stem, extension = os.path.splitext(os.path.basename(generic_path))
    stem = stem.removesuffix(_SANITIZED_SUFFIX) if stem.endswith(_SANITIZED_SUFFIX) else stem + _SANITIZED_SUFFIX
    return os.path.join(workspace, stem + extension)


def _write_dedup_copy(df: pd.DataFrame, path: str) -> None:
    """Copia para el Deduplicador: solo sus columnas, sin separadores de línea y con celdas truncadas."""
    columns = [column for column in DEDUP_COLUMNS if column in df.columns]
    copy = df[columns].apply(lambda column: column.map(clean_cell))
    copy.to_csv(path, index=False, encoding="utf-8")


def _append_pending(df_pending: pd.DataFrame, path: str) -> None:
    """
    Agrega filas a `pending_to_review.csv` sin pisar las que dejó otra etapa (p. ej. la curación).

    Una fila con la misma clave y los mismos datos de la fuente la agregó una ejecución anterior del nodo:
    se reemplaza, porque el motivo y lo enriquecido pueden haber cambiado. La clave sola no alcanza: otro
    lote del mismo workspace puede usar las mismas (`1`, `item_2`).
    """
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        try:
            previous = read_csv(path)
            columns = [
                column for column in df_pending.columns
                if column != QUARANTINE_REASON_COLUMN and not column.startswith((ENRICHED_PREFIX, SUGGESTED_PREFIX))
            ]
            if set(columns) <= set(previous.columns):
                current = set(df_pending[columns].itertuples(index=False, name=None))
                previous = previous[[row not in current for row in previous[columns].itertuples(index=False, name=None)]]
            df_pending = pd.concat([previous, df_pending], ignore_index=True, sort=False).fillna("")
        except Exception as exc:  # noqa: BLE001 - un pending ilegible no debe perder las filas nuevas
            logger.warning("[PreDedupSanitizer] No se pudo leer '%s' para agregar filas: %s", path, exc)
    df_pending.to_csv(path, index=False)


def _enrichment_review_columns(
    state: Mapping[str, Any], generic_path: str, df: pd.DataFrame, quarantined: Sequence[bool],
) -> pd.DataFrame:
    """
    Qué encontró AIRA de cada fila en cuarentena (D3 de la spec 019), solo las columnas con algún valor.

    Sin columnas si el lote no se enriqueció. Los resultados se identifican por la posición de la fila: se
    usan solo si son de este mismo CSV.
    """
    index = df.index[list(quarantined)]
    if not state.get("enrichment_enabled"):
        return pd.DataFrame(index=index)
    with open(generic_path, "rb") as fh:
        fingerprint = fingerprint_of(fh.read())

    def load(key: str) -> RowResults:
        return RowResultStore(state[key]).load(fingerprint) if state.get(key) else {}

    results = load("enrichment_results_path")
    if not results:
        return pd.DataFrame(index=index)
    suggestions = load("enrichment_suggestions_path")
    columns = pd.DataFrame([
        review_columns(row, results.get(position), suggestions.get(position))
        for position, row in enumerate(df.to_dict("records")) if quarantined[position]
    ], index=index)
    return columns.loc[:, (columns != "").any()]


def _schema_error(file: str, path: str, message: str, **context: Any) -> dict[str, Any]:
    logger.error("[PreDedupSanitizer] %s", message)
    return report(build_error("SANITIZER_SCHEMA_INCOMPLETE", _NODE, message, file=file, path=path, **context))


# ---------------------------------------------------------------------------
# Copia de SEDICI
# ---------------------------------------------------------------------------

_SEDICI_PLACEHOLDERS = {"title": "sin dato", "author": "sin dato", "date": "s/f", "type": "desconocido"}


def _sanitize_sedici(state: Mapping[str, Any], out_path: str) -> Optional[dict[str, Any]]:
    """
    Arma la copia de SEDICI (`csv_file1`) para el Deduplicador.

    Esa copia solo sirve para comparar y nunca se importa: en lugar de apartar
    ítems (lo que haría que no se detecten sus duplicados) completa las celdas
    que el backend rechazaría con placeholders.

    Returns:
        Un update de error si al genérico de SEDICI le faltan columnas; None si se escribió la copia.
    """
    sedici_path = state["generic_sedici_csv_path"]
    try:
        df = read_csv(sedici_path)
    except Exception as exc:
        logger.error("[PreDedupSanitizer] Error leyendo '%s': %s", sedici_path, exc)
        return report(build_error(
            "SANITIZER_INPUT_UNREADABLE", _NODE, f"No se pudo leer el CSV genérico de SEDICI '{sedici_path}': {exc}",
            path=sedici_path, detail=str(exc),
        ))

    missing = [column for column in _REQUIRED_COLUMNS if column not in df.columns]
    if missing:
        return _schema_error(
            "sedici", sedici_path,
            f"Al export de SEDICI convertido al formato genérico le faltan columnas obligatorias: {', '.join(missing)}. "
            "Sin ellas no se pueden buscar duplicados. Revisá que el export de SEDICI tenga esos metadatos "
            f"y que el config de crosswalk los mapee (columnas encontradas: {', '.join(df.columns)}).",
            reason="missing_columns", missing_columns=missing, columns_found=list(df.columns),
            config_path=state.get("sedici_crosswalk_config"), rows=len(df),
        )
    for column in _CREATABLE_COLUMNS:
        if column not in df.columns:
            df[column] = ""

    df["id"] = assign_row_keys(df["id"], prefix="sedici_row")
    filled: dict[str, int] = {}
    for column, placeholder in _SEDICI_PLACEHOLDERS.items():
        if column == "author":
            mask = df[column].map(lambda value: is_blank(value) or not has_valid_author(value))
        else:
            mask = df[column].map(is_blank)
        if mask.any():
            df.loc[mask, column] = placeholder
            filled[column] = int(mask.sum())
    if filled:
        logger.warning(
            "[PreDedupSanitizer] Copia de SEDICI para el Deduplicador: placeholders por columna %s "
            "(no se importan; solo evitan que el backend rechace el lote).", filled,
        )

    _write_dedup_copy(df, out_path)
    return None


# ---------------------------------------------------------------------------
# Nodo
# ---------------------------------------------------------------------------

@traceable(name="PreDedupSanitizer", run_type="chain")
def pre_dedup_sanitizer(state: dict) -> dict[str, Any]:
    """
    Paso preventivo: deja los CSV listos para el Deduplicador sin inventar metadatos.

    Entrada: `generic_source_csv_path`, `generic_sedici_csv_path` y el CSV fuente
    (`curated_csv_path` o `source_csv_path`).

    Salida: `generic_source_csv_path` (el genérico saneado), `applied_corrections`, `pending_to_review_csv_path`,
    `sanitized_source_csv_path`, `dedup_row_id_column`, `dedup_source_csv_path`
    y `dedup_sedici_csv_path` (ver el docstring del módulo).
    """
    csv_path = state.get("generic_source_csv_path")
    if not csv_path or not os.path.isfile(csv_path):
        logger.error("[PreDedupSanitizer] Archivo genérico '%s' no encontrado.", csv_path)
        return report(build_error(
            "SANITIZER_INPUT_UNREADABLE", _NODE, f"No existe el CSV genérico a sanitizar: '{csv_path}'.",
            path=csv_path or "",
        ))

    try:
        df = read_csv(csv_path)
    except Exception as exc:
        logger.error("[PreDedupSanitizer] Error leyendo '%s': %s", csv_path, exc)
        return report(build_error(
            "SANITIZER_INPUT_UNREADABLE", _NODE, f"No se pudo leer el CSV genérico '{csv_path}': {exc}",
            path=csv_path, detail=str(exc),
        ))

    # 1. Esquema: lo que falta en el genérico es un problema del config de crosswalk
    missing = [column for column in _REQUIRED_COLUMNS if column not in df.columns]
    if missing:
        return _schema_error(
            "source", csv_path,
            f"Al CSV de origen convertido al formato genérico le faltan columnas obligatorias: {', '.join(missing)}. "
            "Sin ellas no se pueden buscar duplicados. Revisá que el CSV de origen tenga esos datos "
            f"y que el config de crosswalk los mapee (columnas encontradas: {', '.join(df.columns)}).",
            reason="missing_columns", missing_columns=missing, columns_found=list(df.columns),
            config_path=state.get("source_crosswalk_config"), rows=len(df),
        )
    for column in _CREATABLE_COLUMNS:
        if column not in df.columns:
            df[column] = ""

    if df.empty:
        message = "El CSV genérico no tiene registros: no hay nada para deduplicar ni importar."
        logger.warning("[PreDedupSanitizer] %s", message)
        return {"termination": build_termination("empty_batch", "EMPTY_BATCH", phase_of(_NODE), _NODE, message)}

    # 2. CSV fuente: tiene que leerse y estar alineado fila a fila con el genérico
    source_path = state.get("curated_csv_path") or state.get("source_csv_path")
    df_source: Optional[pd.DataFrame] = None
    if source_path:
        try:
            df_source = read_csv(source_path)
        except Exception as exc:
            logger.error("[PreDedupSanitizer] Error leyendo la fuente '%s': %s", source_path, exc)
            return report(build_error(
                "SANITIZER_INPUT_UNREADABLE", _NODE, f"No se pudo leer el CSV fuente '{source_path}': {exc}",
                path=source_path, detail=str(exc),
            ))
        if len(df_source) != len(df):
            raise SourceMisalignedError(
                f"El CSV genérico '{csv_path}' tiene {len(df)} filas y el CSV fuente '{source_path}' "
                f"{len(df_source)}: no se puede relacionar cada ítem con sus metadatos."
            )

    # 3. Clave de fila antes de cualquier corrección: ninguna queda con row_id "nan"
    keys = assign_row_keys(df["id"])
    df["id"] = keys

    # 4. Correcciones verdaderas: fecha inequívoca y tipo con evidencia
    corrections: dict[int, list[dict[str, Any]]] = {}
    rows: list[dict[str, Any]] = []
    for position, row in enumerate(df.to_dict("records")):
        fixed, row_corrections = corrected_row(row)
        rows.append(fixed)
        if row_corrections:
            corrections[position] = [
                {"stage": _STAGE, "row_id": keys[position], **correction} for correction in row_corrections
            ]
    df["date"], df["type"] = [row["date"] for row in rows], [row["type"] for row in rows]

    # 5. Cuarentena: filas que no se pueden importar ni deduplicar sin inventar datos
    reasons = [quarantine_reasons(row) for row in rows]
    quarantined = [bool(row_reasons) for row_reasons in reasons]

    column = common_missing_column(reasons)
    if column:
        return _schema_error(
            "source", csv_path,
            f"Ninguna de las {len(df)} filas tiene un valor utilizable en la columna obligatoria '{column}'. "
            "Revisá que el CSV de origen tenga ese dato y que el config de crosswalk de la fuente "
            "lo mapee desde la columna correcta.",
            reason="column_unusable", missing_columns=[column], columns_found=list(df.columns),
            config_path=state.get("source_crosswalk_config"), rows=len(df),
        )

    workspace = _workspace(state, csv_path)
    updates: dict[str, Any] = {}
    pending_csv: Optional[str] = None
    if any(quarantined):
        pending_csv = _output_path(state, "pending_to_review_csv_path", workspace, "pending_to_review.csv")
        base = df_source if df_source is not None else df
        df_pending = base[quarantined].copy()
        df_pending[ROW_KEY_COLUMN] = [key for key, flag in zip(keys, quarantined) if flag]
        df_pending[QUARANTINE_REASON_COLUMN] = [
            "; ".join(_REASON_TEXT[reason] for reason in row_reasons) for row_reasons in reasons if row_reasons
        ]
        df_pending = df_pending.join(_enrichment_review_columns(state, csv_path, df, quarantined))
        _append_pending(df_pending, pending_csv)
        updates["pending_to_review_csv_path"] = pending_csv
        logger.warning(
            "[PreDedupSanitizer] %d registro(s) sin datos obligatorios fueron a cuarentena en '%s'.",
            sum(quarantined), pending_csv,
        )

    kept = [not flag for flag in quarantined]
    new_corrections = [corr for position, flag in enumerate(kept) if flag for corr in corrections.get(position, [])]
    updates["applied_corrections"] = [*state.get("applied_corrections", []), *new_corrections]

    if not any(kept):
        message = "Todos los registros del lote fueron a cuarentena por datos obligatorios ausentes."
        logger.warning("[PreDedupSanitizer] %s", message)
        updates["termination"] = build_termination("empty_batch", "EMPTY_BATCH", phase_of(_NODE), _NODE, message)
        return updates

    # 6. Escritura: genérico, fuente saneada y copias para el Deduplicador
    df_kept = df[kept]
    sanitized_generic_path = _sanitized_generic_path(csv_path, workspace)
    df_kept.to_csv(sanitized_generic_path, index=False)
    updates["generic_source_csv_path"] = sanitized_generic_path

    if df_source is not None:
        row_key_column = ROW_KEY_COLUMN
        suffix = 2
        while row_key_column in df_source.columns:
            row_key_column = f"{ROW_KEY_COLUMN}_{suffix}"
            suffix += 1
        sanitized = df_source.copy()
        sanitized[row_key_column] = keys
        sanitized_path = _output_path(state, "sanitized_source_csv_path", workspace, "sanitized_source.csv")
        sanitized[kept].to_csv(sanitized_path, index=False)
        updates["sanitized_source_csv_path"] = sanitized_path
        updates["dedup_row_id_column"] = row_key_column

    dedup_source_path = _output_path(state, "dedup_source_csv_path", workspace, "dedup_source.csv")
    _write_dedup_copy(df_kept, dedup_source_path)
    updates["dedup_source_csv_path"] = dedup_source_path

    dedup_sedici_path: Optional[str] = None
    if state.get("generic_sedici_csv_path") and os.path.isfile(state["generic_sedici_csv_path"]):
        dedup_sedici_path = _output_path(state, "dedup_sedici_csv_path", workspace, "dedup_sedici.csv")
        sedici_error = _sanitize_sedici(state, dedup_sedici_path)
        if sedici_error:
            return sedici_error
        updates["dedup_sedici_csv_path"] = dedup_sedici_path

    # 7. Preflight: las copias tienen que pasar la validación del backend
    violations = validate_file(dedup_source_path, "csv_file2")
    if dedup_sedici_path:
        violations += validate_file(dedup_sedici_path, "csv_file1")
    if violations:
        message = (
            f"Las copias para el Deduplicador todavía tienen {len(violations)} error(es) que el backend "
            f"rechazaría (primero: {violations[0].message}). Es un desfase entre el sanitizer y el backend."
        )
        logger.error("[PreDedupSanitizer] %s", message)
        return report(build_error(
            "SANITIZER_PREFLIGHT_FAILED", _NODE, message,
            dedup_source_csv_path=dedup_source_path, dedup_sedici_csv_path=dedup_sedici_path,
            violations=summarize(violations),
        ))

    logger.info(
        "[PreDedupSanitizer] %d ítem(s) listos para deduplicar, %d en cuarentena, %d corrección(es).",
        len(df_kept), sum(quarantined), len(new_corrections),
    )
    return updates
