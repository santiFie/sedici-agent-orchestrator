"""
Utilidades comunes para generadores de crosswalk.
"""

import csv
import fnmatch
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from packages.bulk_import.errors.artifacts import ArtifactReadError

logger = logging.getLogger(__name__)


def save_crosswalk_config_json(
    mappings: list[dict[str, Any]],
    settings: dict[str, Any],
    output_path: str,
) -> str:
    """
    Construye y guarda el archivo JSON de configuración del crosswalk con formato [mappings, settings].

    Args:
        mappings: Lista de diccionarios de mapeo de columnas.
        settings: Diccionario de opciones de separadores y delimitadores.
        output_path: Ruta del archivo JSON a escribir.

    Returns:
        Ruta del archivo guardado.
    """
    config_data = [mappings, settings]
    output_dir = os.path.dirname(os.path.abspath(output_path))
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(config_data, f, indent=2, ensure_ascii=False)

    logger.info("[CrosswalkBase] Configuración guardada en: '%s'", output_path)
    return output_path


def build_mapping_entry(
    left: str,
    replace: str,
    default: str = "",
    required: bool = False,
    filter_rule: str = "trim",
) -> dict[str, Any]:
    """Crea una regla de mapeo con la estructura requerida por CrosswalkClient."""
    return {
        "left": left,
        "replace": replace,
        "default": default,
        "required": required,
        "filter": filter_rule,
    }


_FILE_DELIMITERS = (",", ";", "\t", "|")


def detect_delimiter(sample: str) -> str:
    """
    Delimitador de columnas de un CSV: el que divide la cabecera en más columnas (la coma si empatan).

    No se usa `csv.Sniffer`: acepta cualquier carácter que se repita parejo en las filas, letras
    incluidas (una "U" en un CSV de Springer), y los datos con autores separados por ";" lo confunden.
    """
    lines = sample.splitlines(keepends=True)
    return max(_FILE_DELIMITERS, key=lambda delimiter: len(next(csv.reader(lines, delimiter=delimiter), [])))


def read_csv_headers(csv_path: str) -> list[str]:
    """
    Lee las cabeceras de un archivo CSV, con el delimitador detectado.

    Args:
        csv_path: Ruta al archivo CSV.

    Returns:
        Lista con los nombres de las cabeceras.
    """
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(f"Archivo CSV no encontrado en '{csv_path}'")

    with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
        sample = f.read(4096)
        f.seek(0)
        reader = csv.reader(f, delimiter=detect_delimiter(sample))
        try:
            headers = next(reader)
            return [h.strip() for h in headers if h is not None]
        except StopIteration:
            return []


def read_crosswalk_config(config_path_or_dict: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Carga una configuración de crosswalk desde un path, dict o lista devolviendo (mappings, options).

    Sin config (`None` o vacío, p. ej. con el crosswalk de la fuente salteado) devuelve `([], {})`.
    Un config que se indicó pero no se puede usar es una invariante rota: los configs se validan
    antes de guardarse, así que no se sigue con un mapeo vacío.

    Args:
        config_path_or_dict: Ruta al archivo JSON, o estructura ya cargada.

    Returns:
        Tupla (mappings, options).

    Raises:
        ArtifactReadError: si el archivo no existe, no es JSON válido o no tiene la forma
            `[mappings, options]` (o solo la lista de mappings).
    """
    if not config_path_or_dict:
        return [], {}

    label = config_path_or_dict if isinstance(config_path_or_dict, str) else "<config en memoria>"
    if isinstance(config_path_or_dict, dict):
        return config_path_or_dict.get("mappings", []), config_path_or_dict.get("options", {})
    if isinstance(config_path_or_dict, list):
        data = config_path_or_dict
    elif isinstance(config_path_or_dict, str):
        if not os.path.isfile(config_path_or_dict):
            raise ArtifactReadError(config_path_or_dict, "config", "el archivo no existe")
        try:
            with open(config_path_or_dict, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            raise ArtifactReadError(config_path_or_dict, "config", f"no se pudo leer el JSON: {exc}") from exc
    else:
        raise ArtifactReadError(label, "config", f"tipo de config no soportado: {type(config_path_or_dict).__name__}")

    if isinstance(data, list):
        if len(data) >= 2 and isinstance(data[0], list) and isinstance(data[1], dict):
            return data[0], data[1]
        if len(data) >= 1 and isinstance(data[0], list):
            return data[0], {}
        if len(data) >= 1 and isinstance(data[0], dict):
            return data, {}

    raise ArtifactReadError(label, "config", "la estructura no es [mappings, options]")


@dataclass(frozen=True)
class DiscardedMapping:
    """Un mapeo propuesto por el LLM que el guardrail descartó, y por qué. Es el feedback del reintento."""

    left: str
    replace: str
    reason: str

    def __str__(self) -> str:
        return f"left={self.left!r} → replace={self.replace!r}: {self.reason}"


def columns_of_left(left: str, available_columns: list[str]) -> list[str]:
    """Columnas que usa un `left` de config ("Col", "ColA+ColB" o "author*"), como las busca el motor."""
    parts = [part.strip() for part in left.split("+") if part.strip()]
    return [
        column for column in available_columns
        if any(column == part or fnmatch.fnmatchcase(column, part) for part in parts)
    ]


MULTI_VALUE_FIELDS: tuple[str, ...] = ("author", "subject")


def multi_value_source_columns(mappings: list[dict[str, Any]], available_columns: list[str]) -> list[str]:
    """Columnas del CSV fuente que el config mapea a autores o temas: las únicas que se separan."""
    lefts = [m.get("left") or "" for m in mappings if m.get("replace") in MULTI_VALUE_FIELDS]
    used = {column for left in lefts for column in columns_of_left(left, available_columns)}
    return [column for column in available_columns if column in used]


def build_value_joiner(options: dict[str, Any]) -> Optional[Callable[[str], str]]:
    """
    Función que cambia el separador de la fuente por el de salida, igual que el motor, o None si el
    config no tiene un separador que cambiar.
    """
    joiner = options.get("replace_separator") or "|"
    pattern = options.get("separator_regex")
    if pattern:
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            # Igual que el motor: con un regex inválido los valores quedan sin separar
            logger.warning("[CrosswalkBase] El regex del separador %r no compila: %s", pattern, exc)
            return None
        # `lambda` y no el texto: en `re.sub` una barra invertida del reemplazo sería un escape
        return lambda value: regex.sub(lambda _: joiner, value)
    literal = options.get("original_separator")
    if not literal or literal == joiner:
        return None
    return lambda value: value.replace(literal, joiner)


def resolve_left(left: str, available_columns: list[str]) -> tuple[Optional[str], list[str]]:
    """
    Busca las columnas de un `left` en las cabeceras del CSV (soporta 'ColA+ColB' y 'author*').

    Si una columna no existe tal cual, pero hay una sola que coincide sin distinguir mayúsculas, la
    corrige: es el error más común del LLM y no hace falta otra llamada para arreglarlo. Un comodín
    tiene que coincidir con alguna columna; si solo coincide sin distinguir mayúsculas se reemplaza
    por esas columnas, porque el motor sí las distingue.

    Returns:
        `(left corregido, [])`, o `(None, columnas que no existen)`.
    """
    resolved: list[str] = []
    missing: list[str] = []
    for part in (p.strip() for p in left.split("+")):
        if columns_of_left(part, available_columns):
            resolved.append(part)
            continue
        if "*" in part:
            matches = [c for c in available_columns if fnmatch.fnmatchcase(c.lower(), part.lower())]
            (resolved if matches else missing).extend(matches or [part])
            continue
        matches = [column for column in available_columns if column.strip().lower() == part.lower()]
        if len(matches) == 1:
            logger.info("[CrosswalkBase Guardrail] Columna origen '%s' corregida a '%s'.", part, matches[0])
            resolved.append(matches[0])
        else:
            missing.append(part)
    return (None, missing) if missing else ("+".join(resolved), [])


def validate_column_mappings_base(
    raw_mappings: list[dict[str, Any]],
    available_columns: list[str],
    discarded: Optional[list[DiscardedMapping]] = None,
) -> list[dict[str, Any]]:
    """
    Guardrail base en memoria:
    Verifica que cada mapeo posea 'left' y 'replace' válidos y que las columnas 'left'
    existan en available_columns (incluyendo sintaxis 'ColA+ColB').

    Siempre deja `required=False`: con `true`, crosswalk descarta las filas con la celda vacía (D18).

    Args:
        raw_mappings: Lista de mapeos propuestos por el LLM o deterministas.
        available_columns: Lista de cabeceras disponibles en el CSV de entrada.
        discarded: si se pasa, se le agregan los mapeos descartados con su motivo.

    Returns:
        Lista de mapeos que superan el filtrado base.
    """
    validated: list[dict[str, Any]] = []
    discarded = discarded if discarded is not None else []

    for m in raw_mappings:
        left = (m.get("left") or "").strip()
        replace = (m.get("replace") or "").strip()
        if not left or not replace:
            discarded.append(DiscardedMapping(left, replace, "falta 'left' o 'replace'"))
            continue

        resolved, missing = resolve_left(left, available_columns)
        if resolved is None:
            logger.warning(
                "[CrosswalkBase Guardrail] Columna origen '%s' no encontrada en el CSV. Mapeo omitido.",
                left,
            )
            discarded.append(DiscardedMapping(left, replace, f"no existe en el CSV la columna {', '.join(map(repr, missing))}"))
            continue

        validated.append(
            build_mapping_entry(
                left=resolved,
                replace=replace,
                default=m.get("default") or "",
                required=False,
                filter_rule=m.get("filter", "trim"),
            )
        )

    return validated
