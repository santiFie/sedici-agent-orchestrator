"""
Réplica de la validación de entrada del Deduplicador (rama `develop` del backend).

El endpoint `POST /api/tool/deduplicator/` parsea los dos CSV con
`CsvHandler.csv_to_list` (`deduplicator/core/csv_handler.py`) antes de crear el
job, y ante el primer problema responde `400`. Este módulo replica esas reglas
para que el `PreDedupSanitizer` pueda:

  - detectar las filas que el backend rechazaría y apartarlas o completarlas;
  - verificar, antes de llamar al servicio, que las copias que se envían pasan
    la validación (preflight).

Reglas del backend que se replican:

  - Decodifica con `utf-8-sig` (con `latin-1` de respaldo) y parte el texto con
    `str.splitlines()`. Por eso los separadores de línea Unicode dentro de una
    celda (`LINE_BREAKERS`) rompen la fila aunque estén entre comillas.
  - `csv.DictReader` con delimitador `,`.
  - Columnas obligatorias: `title`, `author`, `date`, `id`, `type`.
  - Cada celda obligatoria tiene que tener algo distinto de espacios.
  - `author` tiene que conservar al menos un autor después de normalizar:
    `normalize_string` (unidecode, minúsculas, sin HTML), sin *stop words*,
    `strip('|')`, `split('|')` y sin la información de autoridad (`::`).
  - El módulo `csv` corta las celdas de más de 131.072 caracteres.

Si el backend cambia esas reglas, hay que actualizar este módulo: es la única
copia en el pipeline.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

MUST_FIELDS: tuple[str, ...] = ("title", "author", "date", "id", "type")
"""Columnas obligatorias (`CsvHandler.must_fields`)."""

DEDUP_COLUMNS: tuple[str, ...] = ("id", "title", "subtitle", "author", "date", "type", "doi", "issn", "isbn")
"""Columnas que usa la deduplicación. Las copias que se envían al servicio solo llevan estas."""

STOP_WORDS: tuple[str, ...] = ("la", "de", "del", "y", "las", "los")
"""*Stop words* que el backend borra de `author`, en el mismo orden."""

LINE_BREAKERS: tuple[str, ...] = (
    "\r", "\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ",
)
"""Caracteres en los que `str.splitlines()` parte una línea."""

FIELD_LIMIT = 131_072
"""`csv.field_size_limit()` por defecto: una celda más larga da `csv.Error`."""

SAFE_CELL_LIMIT = 100_000
"""Largo máximo de una celda en las copias que se envían al Deduplicador."""

_MISSING_LITERALS = frozenset({"nan", "none", "null"})
_HTML_TAG = re.compile(r"<.*?>")
_STOP_WORD_PATTERNS = tuple(re.compile(r"(^|\s)" + word + r"(\s|$)") for word in STOP_WORDS)
_LINE_BREAKER_RE = re.compile("|".join(re.escape(char) for char in LINE_BREAKERS))
_WORD_CHAR = re.compile(r"\w")


@dataclass(frozen=True)
class Violation:
    """Un error que el backend respondería con `400`."""

    code: str                     # E1–E7, como en el informe del Deduplicador
    message: str                  # mensaje equivalente al del backend
    row: Optional[int] = None     # fila de datos (empieza en 1), si aplica
    field: Optional[str] = None   # columna, si aplica

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "row": self.row, "field": self.field}


# ---------------------------------------------------------------------------
# Celdas
# ---------------------------------------------------------------------------

def is_blank(value: Any) -> bool:
    """True si el backend considera vacía la celda (`None` o solo espacios)."""
    return value is None or not str(value).strip()


def is_missing(value: Any) -> bool:
    """
    True si la celda no tiene un dato utilizable: vacía, solo espacios o un
    literal de nulo que dejó otra herramienta (`nan`, `none`, `null`).

    Es más estricta que `is_blank`: el backend acepta `"nan"`, pero no es un dato.
    """
    if is_blank(value):
        return True
    return str(value).strip().lower() in _MISSING_LITERALS


def clean_cell(value: Any) -> str:
    """
    Celda lista para la copia del Deduplicador: sin `LINE_BREAKERS` (se cambian
    por un espacio) y con a lo sumo `SAFE_CELL_LIMIT` caracteres.
    """
    if value is None:
        return ""
    text = _LINE_BREAKER_RE.sub(" ", str(value))
    return text[:SAFE_CELL_LIMIT]


# ---------------------------------------------------------------------------
# Autores
# ---------------------------------------------------------------------------

def _fold_accents(text: str) -> str:
    """
    Aproximación de `unidecode`: descompone (NFKD) y saca las marcas combinantes.

    Alcanza para las *stop words*, que son ASCII ("Lá" → "la"). Los casos en que
    `unidecode` deja el texto vacío (emojis, símbolos) se cubren en
    `has_valid_author` exigiendo al menos un carácter de palabra.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def normalize_authors(raw: Any) -> list[str]:
    """Autores como los deja `CsvHandler.csv_to_list` (sin el paso de `unidecode`)."""
    text = _HTML_TAG.sub("", _fold_accents(str(raw if raw is not None else "")).lower().strip())
    for pattern in _STOP_WORD_PATTERNS:
        text = pattern.sub(" ", text).strip()
    parts = text.strip("|").split("|")
    return [part.partition("::")[0].strip() for part in parts if part.strip() != ""]


def has_valid_author(raw: Any) -> bool:
    """
    True si `author` conserva algún autor después de la normalización del backend.

    Es conservadora: además pide que algún autor tenga un carácter de palabra,
    así un valor que `unidecode` vaciaría (`"😀"`) o que solo tiene información
    de autoridad (`"::x"`) no se da por válido.
    """
    return any(_WORD_CHAR.search(author) for author in normalize_authors(raw))


# ---------------------------------------------------------------------------
# Filas y archivos
# ---------------------------------------------------------------------------

def backend_row_errors(row: Mapping[str, Any]) -> list[str]:
    """
    Campos obligatorios de una fila que el backend rechazaría, en el orden en que los revisa.

    `author` aparece si está vacío o si queda sin autores válidos al normalizar.
    """
    fields = [field for field in MUST_FIELDS if is_blank(row.get(field))]
    if "author" not in fields and not has_valid_author(row.get("author")):
        fields.append("author")
    return fields


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def validate_text(text: str, file_label: str = "archivo CSV") -> list[Violation]:
    """
    Valida un CSV ya decodificado con las reglas de `csv_to_list`.

    A diferencia del backend, que corta en el primer error, junta todos los
    errores de las filas. Los errores de archivo (E1, E2, E3, E6, E7) cortan.
    """
    lines = text.splitlines()
    if not lines or not text.strip():
        return [Violation("E1", f"El {file_label} está vacío")]

    reader = csv.DictReader(lines, delimiter=",")
    try:
        fieldnames = reader.fieldnames
    except csv.Error as exc:
        return [Violation("E7", f"Fallo al procesar {file_label}: {exc}")]
    if not fieldnames:
        return [Violation("E2", f"El {file_label} no contiene encabezados válidos")]

    missing = [field for field in MUST_FIELDS if field not in fieldnames]
    if missing:
        return [Violation("E3", f"En {file_label}: faltan las columnas obligatorias {missing}")]

    violations: list[Violation] = []
    count = 0
    try:
        for idx, row in enumerate(reader, start=1):
            count = idx
            # El límite de `csv` es global y otros módulos lo suben (`metadata_mapper`):
            # se verifica explícitamente con el valor por defecto que usa el backend.
            oversized = next((key for key, value in row.items()
                              if isinstance(value, str) and len(value) > FIELD_LIMIT), None)
            if oversized is not None:
                violations.append(Violation(
                    "E7", f"Fallo al procesar {file_label}: field larger than field limit ({FIELD_LIMIT})",
                    row=idx, field=oversized,
                ))
                return violations
            for field in backend_row_errors(row):
                if field == "author" and not is_blank(row.get("author")):
                    violations.append(Violation(
                        "E5",
                        f"En {file_label} (fila {idx}): el campo obligatorio 'author' no contiene autores válidos tras normalizar.",
                        row=idx, field="author",
                    ))
                else:
                    violations.append(Violation(
                        "E4",
                        f"En {file_label} (fila {idx}): el campo obligatorio '{field}' no puede estar vacío.",
                        row=idx, field=field,
                    ))
    except csv.Error as exc:
        violations.append(Violation("E7", f"Fallo al procesar {file_label}: {exc}", row=count + 1))
        return violations

    if count == 0:
        return [Violation("E6", f"El {file_label} no contiene registros de datos")]
    return violations


def validate_file(path: str, file_label: str = "archivo CSV") -> list[Violation]:
    """Valida un CSV en disco con las reglas de `csv_to_list` (ver `validate_text`)."""
    with open(path, "rb") as fh:
        return validate_text(_decode(fh.read()), file_label)


def summarize(violations: Iterable[Violation], limit: int = 20) -> list[dict[str, Any]]:
    """Las primeras `limit` violaciones como dicts, para el `context` de un error."""
    out: list[dict[str, Any]] = []
    for violation in violations:
        if len(out) >= limit:
            break
        out.append(violation.as_dict())
    return out
