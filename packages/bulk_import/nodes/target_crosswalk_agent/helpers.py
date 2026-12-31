"""
Funciones de soporte para el agente de generación de crosswalk hacia SEDICI.

Implementa:
  - Carga y validación contra el catálogo formal de metadatos de SEDICI.
  - Nivel 1: Composición determinista de campos genéricos conocidos hacia SEDICI.
  - Extracción y formateo de muestras para columnas remanentes (Nivel 2).
  - Nivel 3: Validación contra lista blanca (guardrail) y fusión de configuraciones.
"""

import csv
import itertools
import json
import logging
import os
import re
from typing import Any, Optional

import pandas as pd

from packages.bulk_import.errors.artifacts import ArtifactReadError
from packages.bulk_import.nodes.crosswalk_base.helpers import (
    DiscardedMapping,
    build_mapping_entry,
    columns_of_left,
    read_crosswalk_config,
    resolve_left,
    save_crosswalk_config_json,
)
from packages.bulk_import.nodes.dedup_input_rules import is_missing
from packages.bulk_import.nodes.enrichment_rules import CATALOG_ONLY_COLUMNS

logger = logging.getLogger(__name__)

# Ruta por defecto al catálogo de metadatos de SEDICI
SEDICI_SCHEMA_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "schemas", "sedici_metadata_schema.json")
)

# Mapeo canónico estándar: Formato Genérico → Metadato oficial de SEDICI
CANONICAL_GENERIC_TO_SEDICI: dict[str, str] = {
    "title": "dc.title[es]",
    "author": "sedici.creator.person[es]",
    "date": "dc.date.issued",
    "description": "dc.description.abstract[es]",
    "subject": "sedici.subject.materias[es]",
    "citation": "sedici.relation.journalTitle[es]",
    "doi": "sedici.identifier.doi",
    "issn": "sedici.identifier.issn",
    "isbn": "sedici.identifier.isbn",
    "type": "dc.type",
    "subtitle": "sedici.title.subtitle[es]",
    # Solo los completa el enriquecimiento (`CATALOG_ONLY_COLUMNS`)
    "volume_issue": "sedici.relation.journalVolumeAndIssue[es]",
    "pages": "dc.format.extent[es]",
    "publisher": "dc.publisher[es]",
    "language": "dc.language[es]",
}


def load_sedici_catalog(schema_path: Optional[str] = None) -> list[dict[str, Any]]:
    """Carga el catálogo JSON de metadatos oficiales de SEDICI."""
    path = schema_path or SEDICI_SCHEMA_PATH
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Catálogo de metadatos de SEDICI no encontrado en '{path}'")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_valid_sedici_fields(catalog: list[dict[str, Any]]) -> tuple[dict[str, dict], set[str], set[str]]:
    """
    Extrae estructuras de validación rápida a partir del catálogo:
      - schema_by_field: dict {field: schema_dict}
      - valid_base_fields: conjunto de nombres de campo base (sin calificadores de idioma)
      - allow_lang_fields: conjunto de campos que admiten calificadores como [es], [en]
    """
    schema_by_field = {entry["field"]: entry for entry in catalog}
    valid_base_fields = set(schema_by_field.keys())
    allow_lang_fields = {entry["field"] for entry in catalog if entry.get("allow_lang_qualifier", False)}
    return schema_by_field, valid_base_fields, allow_lang_fields




def map_generic_to_sedici_level1(
    reconciled_columns: list[str],
    source_crosswalk_cfg: Any,
) -> tuple[list[dict[str, Any]], set[str]]:
    """
    Nivel 1 determinista:
    Mapea automáticamente las columnas del CSV reconciliado hacia SEDICI
    utilizando el conocimiento adquirido en el Paso 1 (source -> generic)
    y las reglas canónicas de generic -> SEDICI.

    Returns:
        level1_mappings: Lista de dicts con mappings para SEDICI.
        covered_source_cols: Conjunto de columnas del CSV reconciliado que quedaron cubiertas.
    """
    level1_mappings: list[dict[str, Any]] = []
    covered_source_cols: set[str] = set()
    reconciled_set = set(reconciled_columns)

    mappings_p1, _ = read_crosswalk_config(source_crosswalk_cfg)

    # 1. Proyectar mappings previos (Paso 1: source -> generic -> SEDICI)
    for m in mappings_p1:
        left = m.get("left", "").strip()
        generic_field = m.get("replace", "").strip().lower()
        if not left or not generic_field:
            continue

        sedici_target = CANONICAL_GENERIC_TO_SEDICI.get(generic_field)
        if not sedici_target:
            continue

        # Columnas compuestas (soporta concatenaciones con '+')
        parts = {p.strip() for p in left.split("+")}
        if parts.issubset(reconciled_set):
            level1_mappings.append(
                build_mapping_entry(
                    left=left,
                    replace=sedici_target,
                    default=m.get("default", ""),
                    required=False,  # true descartaría las filas con la celda vacía (D20)
                    filter_rule=m.get("filter", "trim"),
                )
            )
            covered_source_cols.update(parts)

    # 2. Cobertura de columnas remanentes con nombre genérico directo (ej: 'doi', 'issn')
    for col in reconciled_columns:
        if col in covered_source_cols:
            continue

        sedici_target = CANONICAL_GENERIC_TO_SEDICI.get(col.strip().lower())
        if sedici_target:
            level1_mappings.append(
                build_mapping_entry(
                    left=col,
                    replace=sedici_target,
                    required=False,
                )
            )
            covered_source_cols.add(col)

    return level1_mappings, covered_source_cols



def prefer_source_columns(mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Quita los datos del catálogo (`CATALOG_ONLY_COLUMNS`) que van al mismo metadato que otra columna.

    La fuente puede traer el dato con su nombre (`Publisher`, `Journal Volume`), que se mapea por otra vía. El
    motor no combina dos columnas con el mismo destino: gana la última, y podría pisar un valor de la fuente.
    Donde la fuente está vacía, el dato del catálogo lo pone `fill_from_catalog`.
    """
    from_source = {_base_field(m["replace"]) for m in mappings if m["left"] not in CATALOG_ONLY_COLUMNS}
    return [
        m for m in mappings
        if m["left"] not in CATALOG_ONLY_COLUMNS or _base_field(m["replace"]) not in from_source
    ]


def _base_field(sedici_field: str) -> str:
    """El metadato sin el calificador de idioma."""
    return sedici_field.partition("[")[0].strip()


def _replaced_catalog_columns(columns: list[str], mappings: list[dict[str, Any]]) -> dict[str, list[str]]:
    """
    Columnas del catálogo sin mapeo propio porque la fuente ya tiene las suyas para ese metadato
    (`prefer_source_columns`), con el `left` de esos mapeos en el orden del config.
    """
    used = {column for m in mappings for column in columns_of_left(str(m.get("left", "")), columns)}
    replaced = {
        column: [m["left"] for m in mappings if _base_field(m["replace"]) == _base_field(CANONICAL_GENERIC_TO_SEDICI[column])]
        for column in CATALOG_ONLY_COLUMNS if column in columns and column not in used
    }
    return {column: lefts for column, lefts in replaced.items() if lefts}


def fill_from_catalog(df: pd.DataFrame, mappings: list[dict[str, Any]]) -> pd.DataFrame:
    """
    Completa con el dato del catálogo las filas donde las columnas de la fuente para ese metadato están vacías.

    Lo escribe en la columna del último mapeo, que es el que vale para el motor. Una fila con algún valor de la
    fuente no se toca. Devuelve una copia.
    """
    out = df.copy()
    columns = list(df.columns)
    for column, lefts in _replaced_catalog_columns(columns, mappings).items():
        sources = [columns_of_left(left, columns) for left in lefts]
        names = [name for group in sources for name in group]
        if not sources[-1]:
            continue
        empty = df[names].map(is_missing).all(axis=1) & ~df[column].map(is_missing)
        out.loc[empty, sources[-1][0]] = df.loc[empty, column]
    return out


def identify_remnant_columns(
    reconciled_columns: list[str],
    covered_source_cols: set[str],
) -> list[str]:
    """Devuelve las columnas del CSV reconciliado que no fueron cubiertas en el Nivel 1."""
    return [col for col in reconciled_columns if col not in covered_source_cols]


def find_omitted_columns(columns: list[str], mappings: list[dict[str, Any]]) -> list[str]:
    """
    Columnas del CSV reconciliado que ningún mapeo usa: sus datos no llegan a SEDICI.

    No incluye las del catálogo que reemplaza una de la fuente: `fill_from_catalog` usa sus datos.
    """
    used = {column for m in mappings for column in columns_of_left(str(m.get("left", "")), columns)}
    used |= set(_replaced_catalog_columns(columns, mappings))
    return [column for column in columns if column not in used]


def read_remnant_samples(csv_path: str, remnant_cols: list[str], max_rows: int = 3) -> str:
    """
    Lee las primeras filas de las columnas remanentes y las formatea para el prompt.

    Raises:
        ArtifactReadError: si el CSV reconciliado no existe o no se puede leer. El texto del error
            nunca llega al prompt como si fueran muestras.
    """
    if not remnant_cols:
        return "No hay columnas remanentes."
    if not os.path.isfile(csv_path):
        raise ArtifactReadError(csv_path, "csv", "el archivo no existe")

    samples: dict[str, list[str]] = {col: [] for col in remnant_cols}
    try:
        with open(csv_path, "r", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for i, row in enumerate(reader):
                if i >= max_rows:
                    break
                for col in remnant_cols:
                    val = row.get(col, "")
                    if val is not None and str(val).strip():
                        samples[col].append(str(val).strip())
    except (OSError, csv.Error) as exc:
        raise ArtifactReadError(csv_path, "csv", str(exc)) from exc

    lines = []
    for col in remnant_cols:
        val_list = samples.get(col, [])
        sample_str = ", ".join(f"'{v[:80]}'" for v in val_list[:max_rows]) if val_list else "(sin valores)"
        lines.append(f"- Columna '{col}': Muestras -> [{sample_str}]")

    return "\n".join(lines)


def format_sedici_catalog_for_prompt(catalog: list[dict[str, Any]]) -> str:
    """Formatea el catálogo de metadatos de SEDICI de manera sintética y clara para el LLM."""
    lines = []
    for item in catalog:
        f = item["field"]
        lbl = item.get("label", "")
        desc = item.get("description", "")
        multival = " (multivalor)" if item.get("multivalue") else ""
        lang = " [admite calificador [es]/[en]]" if item.get("allow_lang_qualifier") else ""
        lines.append(f"- `{f}` ({lbl}){multival}{lang}: {desc}")
    return "\n".join(lines)


def validate_and_filter_target_mappings(
    raw_mappings: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
    reconciled_columns: list[str],
    discarded: Optional[list[DiscardedMapping]] = None,
) -> list[dict[str, Any]]:
    """
    Nivel 3 Guardrail Determinista:
    Verifica que cada mapeo propuesto por el LLM:
      1. Tenga un 'left' que exista en el CSV reconciliado (corrige diferencias de mayúsculas).
      2. Tenga un 'replace' que sea un metadato formalmente válido de SEDICI.
      3. Ajusta o corrige automáticamente calificadores de idioma.
      4. Si el LLM inventa un campo inexistente pero relacionado a identificadores,
         lo redirige a 'sedici.identifier.other'. Si no es recuperable, lo descarta.

    Args:
        discarded: si se pasa, se le agregan los mapeos descartados con su motivo.
    """
    discarded = discarded if discarded is not None else []
    _, valid_base_fields, allow_lang_fields = get_valid_sedici_fields(catalog)
    validated: list[dict[str, Any]] = []

    for m in raw_mappings:
        left = (m.get("left") or "").strip()
        replace = (m.get("replace") or "").strip()
        if not left or not replace:
            discarded.append(DiscardedMapping(left, replace, "falta 'left' o 'replace'"))
            continue

        # Validar que left exista en el CSV (o soporte '+' de columnas existentes)
        resolved, missing = resolve_left(left, reconciled_columns)
        if resolved is None:
            logger.warning(
                "[TargetCrosswalk Guardrail] Columna origen '%s' no existe en el CSV. Mapeo omitido.",
                left
            )
            discarded.append(DiscardedMapping(left, replace, f"no existe en el CSV la columna {', '.join(map(repr, missing))}"))
            continue

        # Analizar replace (puede contener calificador [es], [en])
        match = re.match(r"^([a-zA-Z0-9\._\-]+)(?:\[([a-zA-Z]{2})\])?$", replace)
        if not match:
            logger.warning("[TargetCrosswalk Guardrail] Formato de metadato inválido: '%s'", replace)
            discarded.append(DiscardedMapping(left, replace, "el 'replace' no tiene el formato de un metadato de SEDICI"))
            continue

        base_field = match.group(1)
        lang_qual = match.group(2)

        # Validación contra lista blanca
        if base_field in valid_base_fields:
            if lang_qual and base_field not in allow_lang_fields:
                # El campo no admite calificador de idioma, se remueve
                replace_final = base_field
            else:
                replace_final = replace
        else:
            # Campo no reconocido: heurística de rescate o descarte
            if "identifier" in base_field or "id" in base_field.lower():
                replace_final = "sedici.identifier.other"
                logger.info(
                    "[TargetCrosswalk Guardrail] Campo '%s' no catalogado redirigido a 'sedici.identifier.other'",
                    replace
                )
            else:
                logger.warning(
                    "[TargetCrosswalk Guardrail] Campo '%s' no existe en el catálogo de SEDICI. Mapeo descartado.",
                    replace
                )
                discarded.append(DiscardedMapping(left, replace, "ese metadato no existe en el catálogo de SEDICI"))
                continue

        validated.append(
            build_mapping_entry(
                left=resolved,
                replace=replace_final,
                default=m.get("default") or "",
                required=False,
                filter_rule=m.get("filter", "trim"),
            )
        )

    return validated


def separator_settings_from_source(source_opts: dict[str, Any]) -> dict[str, Any]:
    """
    Opciones de separador para el config hacia SEDICI, tomadas del config de la fuente.

    El `separator_regex` no se copia: el motor lo aplicaría también a los títulos y resúmenes. Los
    autores y temas ya llegan separados en el CSV reconciliado (`separate_multi_values`).
    """
    return {
        "original_separator": source_opts.get("original_separator", "||"),
        "replace_separator": source_opts.get("replace_separator", "||"),
        "file_delimiter": source_opts.get("file_delimiter", ","),
    }


def build_and_save_target_config(
    level1_mappings: list[dict[str, Any]],
    level2_mappings: list[dict[str, Any]],
    source_config_path_or_dict: Any,
    output_path: str,
) -> str:
    """
    Fusiona mappings del Nivel 1 y Nivel 2, extrae opciones de separador y delimitador,
    y guarda el archivo JSON compatible con CrosswalkClient reutilizando la utilidad base.
    """
    merged_mappings: list[dict[str, Any]] = []
    seen_lefts: set[str] = set()

    # level1_mappings se procesa primero
    for m in itertools.chain(level1_mappings, level2_mappings):
        left = m["left"]
        if left not in seen_lefts:
            merged_mappings.append(m)
            seen_lefts.add(left)

    # Extraer opciones de separador
    _, source_opts = read_crosswalk_config(source_config_path_or_dict)
    options = separator_settings_from_source(source_opts)

    return save_crosswalk_config_json(
        mappings=merged_mappings,
        settings=options,
        output_path=output_path,
    )


def validate_target_config_compatibility(
    config_source: Any,
    reconciled_columns: list[str],
    catalog: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Valida si una configuración de crosswalk hacia SEDICI es compatible con
    las columnas del CSV reconciliado actual y el catálogo oficial de SEDICI.

    Detecta:
      - Columnas 'left' faltantes en reconciled_columns.
      - Metadatos 'replace' inexistentes o inválidos en SEDICI.
      - Mapeos válidos que pueden ser preservados.

    Returns:
        Dict con:
          - is_valid (bool): True si todos los mappings son 100% compatibles.
          - incompatible_mappings (list): Mappings cuya columna 'left' no existe.
          - invalid_target_fields (list): Mappings cuyo metadato 'replace' no es válido en SEDICI.
          - valid_mappings (list): Mappings conformes que no requieren corrección.
          - settings (dict): Opciones de separador y delimitador leídas.
          - message (str): Resumen diagnóstico del análisis.
    """
    # Un config que no se puede leer no se repara con el LLM: `ArtifactReadError` → fatal
    mappings, settings = read_crosswalk_config(config_source)

    if not mappings:
        return {
            "is_valid": False,
            "incompatible_mappings": [],
            "invalid_target_fields": [],
            "valid_mappings": [],
            "settings": settings,
            "message": "La configuración provista no contiene mapeos de columnas válidos.",
        }

    _, valid_base_fields, allow_lang_fields = get_valid_sedici_fields(catalog)
    reconciled_set = set(reconciled_columns)

    incompatible_mappings: list[dict[str, Any]] = []
    invalid_target_fields: list[dict[str, Any]] = []
    valid_mappings: list[dict[str, Any]] = []

    for m in mappings:
        if not isinstance(m, dict):
            continue
        left = str(m.get("left", "")).strip()
        replace = str(m.get("replace", "")).strip()

        if not left or not replace:
            incompatible_mappings.append({
                "mapping": m,
                "reason": "Mapeo incompleto (falta 'left' o 'replace')",
            })
            continue

        # Validar columnas origen (left), soportando concatenaciones con '+'
        parts = [p.strip() for p in left.split("+") if p.strip()]
        missing_parts = [p for p in parts if p not in reconciled_set]

        if missing_parts:
            incompatible_mappings.append({
                "mapping": m,
                "missing_parts": missing_parts,
                "reason": f"Columna(s) no encontradas en el CSV reconciliado: {missing_parts}",
            })
            continue

        # Validar campo destino (replace)
        match = re.match(r"^([a-zA-Z0-9\._\-]+)(?:\[([a-zA-Z]{2})\])?$", replace)
        if not match:
            invalid_target_fields.append({
                "mapping": m,
                "reason": f"Sintaxis de metadato SEDICI inválida: '{replace}'",
            })
            continue

        base_field = match.group(1)
        if base_field not in valid_base_fields:
            invalid_target_fields.append({
                "mapping": m,
                "reason": f"Metadato '{replace}' no existe en el catálogo formal de SEDICI",
            })
            continue

        valid_mappings.append(m)

    is_valid = (len(incompatible_mappings) == 0 and len(invalid_target_fields) == 0)

    if is_valid:
        msg = f"Configuración 100% compatible ({len(valid_mappings)} mapeos verificados)."
    else:
        msg = (
            f"Incompatibilidades detectadas: {len(incompatible_mappings)} mapeos con columnas inexistentes, "
            f"{len(invalid_target_fields)} mapeos con metadatos de destino inválidos."
        )

    return {
        "is_valid": is_valid,
        "incompatible_mappings": incompatible_mappings,
        "invalid_target_fields": invalid_target_fields,
        "valid_mappings": valid_mappings,
        "settings": settings,
        "message": msg,
    }


def format_repair_prompt(
    catalog: list[dict[str, Any]],
    incompatible_mappings: list[dict[str, Any]],
    invalid_target_fields: list[dict[str, Any]],
    valid_mappings: list[dict[str, Any]],
    csv_path: str,
    available_columns: list[str],
) -> str:
    """
    Construye el prompt especializado para que el LLM repare las incompatibilidades
    detectadas en la configuración provista por el usuario.
    """
    catalog_text = format_sedici_catalog_for_prompt(catalog)
    samples_text = read_remnant_samples(csv_path, available_columns, max_rows=3)

    incompatibles_lines: list[str] = []
    for item in incompatible_mappings:
        m = item.get("mapping", {})
        reason = item.get("reason", "")
        incompatibles_lines.append(
            f"- Mapeo fallido: `left='{m.get('left')}'` -> `replace='{m.get('replace')}'` | Causa: {reason}"
        )
    for item in invalid_target_fields:
        m = item.get("mapping", {})
        reason = item.get("reason", "")
        incompatibles_lines.append(
            f"- Metadato destino inválido: `left='{m.get('left')}'` -> `replace='{m.get('replace')}'` | Causa: {reason}"
        )

    valid_lines: list[str] = [
        f"- `left='{m.get('left')}'` -> `replace='{m.get('replace')}'`"
        for m in valid_mappings
    ]

    incompatibles_str = "\n".join(incompatibles_lines) if incompatibles_lines else "(Ninguno)"
    valid_str = "\n".join(valid_lines) if valid_lines else "(Ninguno)"

    return (
        "Sos un experto en catalogación y mapeo de metadatos bibliográficos para el repositorio SEDICI / DSpace de la UNLP.\n"
        "El usuario proporcionó una configuración personalizada de crosswalk que presenta incompatibilidades "
        "con el archivo CSV reconciliado actual. Tu tarea es CORREGIR ÚNICAMENTE los mapeos incompatibles.\n\n"
        "<mapeos_incompatibles_a_corregir>\n"
        f"{incompatibles_str}\n"
        "</mapeos_incompatibles_a_corregir>\n\n"
        "<mapeos_validos_preservados>\n"
        "Los siguientes mapeos ya son válidos y serán conservados automáticamente. NO los dupliques:\n"
        f"{valid_str}\n"
        "</mapeos_validos_preservados>\n\n"
        "<columnas_disponibles_en_el_csv_con_muestras>\n"
        f"{samples_text}\n"
        "</columnas_disponibles_en_el_csv_con_muestras>\n\n"
        "<catalogo_sedici>\n"
        f"{catalog_text}\n"
        "</catalogo_sedici>\n\n"
        "<instrucciones>\n"
        "1. Para cada mapeo en <mapeos_incompatibles_a_corregir>, analiza cuál de las columnas disponibles en el CSV "
        "corresponde según su semántica y muestras de valores.\n"
        "2. Si la columna original del mapeo no tiene equivalente en el CSV o es superflua, omítela.\n"
        "3. Si el problema era un metadato 'replace' inválido, busca en el <catalogo_sedici> el metadato formal exacto.\n"
        "4. Llama a la herramienta `save_column_mappings` enviando la lista de mapeos corregidos con tu razonamiento en `thought`.\n"
        "</instrucciones>\n"
    )

