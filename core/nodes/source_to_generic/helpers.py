"""
Helpers del agente generador de crosswalk config.

Este módulo agrupa las funciones de soporte utilizadas por el nodo
`generate_source_crosswalk_config`:

  - Lectura y formateo de muestras del CSV fuente.
  - Ejecución del crosswalk sobre un subconjunto de filas para validación
    (vía API REST, usando CrosswalkClient).
  - Descripción de las columnas del formato genérico destino.
  - Selección del separador multivalor entre candidatos (con LLM; la parte determinista está en `separators.py`).
  - Validación determinista del config generado (sin LLM).
  - [Legado] Validación del separador con LLM secundario (deprecado).
"""

import asyncio
import io
import os
import re
import sys
import json
import logging
import tempfile
import fnmatch
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

from langchain_core.language_models.chat_models import BaseChatModel

from core.errors.artifacts import ArtifactReadError
from core.utils.config import config
from core.utils.get_local_model import FallbackLLM
from core.utils.llm_content import message_text
from core.utils.prompt_loader import load_agent_prompt
from core.clients.crosswalk_client import CrosswalkClient
from core.nodes.crosswalk_base.helpers import detect_delimiter
from core.nodes.source_to_generic import separators
from core.nodes.source_to_generic.separators import SeparatorEvaluation, SeparatorKind


# ---------------------------------------------------------------------------
# Lectura y formateo de muestras del CSV
# ---------------------------------------------------------------------------

def _read_csv_head(csv_path: str, n: int = 5) -> list[dict[str, str]]:
    """
    Lee las primeras n filas del CSV fuente y las devuelve
    como lista de dicts. Infiere el delimiter automáticamente.
    Seleccionamos basándonos en la cantidad de caracteres, aplicándolo a columnas 
    que probablemente sean de autores para evitar falsos positivos con títulos largos.
    """
    import csv as _csv
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            sample = f.read(4096)
            f.seek(0)
            reader = _csv.DictReader(f, delimiter=detect_delimiter(sample))
            rows = []
            
            # Heurística: seleccionar los que tengan más de N caracteres
            # (con N aprox más de un autor) y leer los primeros X caracteres (a lo sumo 5 autores).
            MIN_CHARS = 35
            MAX_CHARS = 100
            
            fallback_rows = []
            for row in reader:
                if len(rows) >= n:
                    break
                
                has_long_author = False
                processed_row = {}
                for k, v in row.items():
                    if v:
                        # Buscamos columnas que puedan ser autores para aplicar el criterio de longitud
                        is_author_col = k and any(x in k.lower() for x in ["author", "autor", "creator", "person"])
                        if is_author_col and len(v) >= MIN_CHARS:
                            has_long_author = True
                        
                        # Truncamos los primeros X caracteres
                        processed_row[k] = v[:MAX_CHARS]
                    else:
                        processed_row[k] = v
                
                if len(fallback_rows) < n:
                    fallback_rows.append(processed_row)
                    
                if has_long_author:
                    rows.append(processed_row)
            
            # Si no hay suficientes filas que cumplan la condición, rellenamos
            if len(rows) < n:
                for row in fallback_rows:
                    if len(rows) >= n:
                        break
                    if row not in rows:
                        rows.append(row)
                        
        return rows
    except (OSError, UnicodeDecodeError, _csv.Error) as exc:
        # El CSV de la fuente ya pasó por ValidateInputCSVs: si no se puede leer, es una invariante rota
        raise ArtifactReadError(csv_path, "csv", str(exc)) from exc


def _format_csv_head_for_prompt(head_rows: list[dict]) -> str:
    """
    Formatea header y primeras filas del CSV como texto estructurado
    para incluir en el prompt del LLM.
    """
    if not head_rows:
        return "(CSV vacío o no se pudo leer)"

    columns = list(head_rows[0].keys())
    lines = [
        f"Columnas ({len(columns)}): {', '.join(columns)}",
        "",
        "Muestras de valores por columna (primeras 3 filas no vacías):",
    ]
    MAX_SAMPLE_CHARS = 30
    for col in columns:
        values = [row.get(col, "") for row in head_rows]
        non_empty = [v for v in values if v.strip()]
        sample = [v[:MAX_SAMPLE_CHARS] for v in non_empty[:3]] if non_empty else ["(vacío)"]
        lines.append(f"  - {col}: {sample}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validación del crosswalk sobre una muestra de filas
# ---------------------------------------------------------------------------

async def _create_validation_sample(
    csv_path: str, config_path: str, n: int = 3
) -> list[dict]:
    """
    Ejecuta el crosswalk sobre las primeras n filas del CSV via API REST.

    Escribe las primeras n filas en un CSV temporal, lo envía junto con el
    config al endpoint POST /api/tool/crosswalk/ a través de CrosswalkClient,
    y parsea el CSV resultante devuelto por la API.

    Args:
        csv_path:    Path al CSV fuente completo.
        config_path: Path al JSON de crosswalk config generado.
        n:           Cantidad de filas a usar en la muestra de validación.

    Returns:
        Lista de dicts con las filas transformadas; vacía si el CSV no tiene filas.

    Raises:
        CrosswalkApiError, httpx.HTTPError: si el servicio falla. No se convierten en una lista
            vacía: el LLM recibiría "faltan columnas" por un problema que no es suyo (H6).
    """
    import csv as _csv_mod

    # Lectura del CSV y escritura de la muestra temporal: en un hilo
    sample_path = await asyncio.to_thread(_write_validation_sample, csv_path, n)
    if sample_path is None:
        return []

    try:
        async with CrosswalkClient() as client:
            result_bytes = await client.run_crosswalk(
                csv_path=sample_path,
                config_path=config_path,
                description={"source": "validation_sample", "rows": n},
            )
        # Parsear el CSV resultante desde los bytes devueltos
        reader = _csv_mod.DictReader(io.StringIO(result_bytes.decode("utf-8")))
        return list(reader)
    finally:
        await asyncio.to_thread(_remove_quietly, sample_path)


def _write_validation_sample(csv_path: str, n: int) -> Optional[str]:
    """
    Escribe las primeras `n` filas de `csv_path` en un CSV temporal y devuelve su ruta.

    Devuelve None si el CSV no tiene filas. Es síncrona: se llama con `asyncio.to_thread`.
    """
    import csv as _csv_mod

    head = _read_csv_head(csv_path, n=n)
    if not head:
        return None

    tf_in = tempfile.NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, encoding="utf-8"
    )
    # Mismo delimitador que la fuente: es el que declara el config (`file_delimiter`) y el que usa la API
    writer = _csv_mod.DictWriter(
        tf_in, fieldnames=list(head[0].keys()), delimiter=_load_csv_rows(csv_path)[0],
    )
    writer.writeheader()
    writer.writerows(head)
    tf_in.close()
    return tf_in.name


def _remove_quietly(path: str) -> None:
    """Borra un archivo temporal; ignora el error si ya no existe."""
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Descripción de columnas del formato genérico destino
# ---------------------------------------------------------------------------

GENERIC_COLUMNS = {
    "id": "Identificador único del documento (id nativo, handle, etc. OBLIGATORIO para el deduplicador). Usar siempre la columna 'id' presente en el CSV.",
    "title": "Título del documento (OBLIGATORIO para la deduplicación)",
    "author": "Autor/es",
    "date": "Fecha de publicación (generalmente año)",
    "description": "Resumen o abstract",
    "subject": "Palabras clave o materias",
    "type": "Tipo de documento (artículo, libro, tesis, etc.)",
    "subtitle": "Subtítulo",
    "issn": "ISSN",
    "doi": "DOI",
    "isbn": "ISBN",
    "citation": "Cita bibliográfica completa del documento (ej. columna 'Citation'), o en su defecto el nombre de la revista o título del libro en el que se publicó",
}


def _build_generic_columns_description() -> str:
    """Genera la descripción de columnas destino para el prompt."""
    lines = []
    for col, desc in GENERIC_COLUMNS.items():
        lines.append(f"  - {col}: {desc}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Detección determinista de separador (sin LLM)
# ---------------------------------------------------------------------------

# Estrategias conocidas: (patrón_compilado, tipo, valor_canónico)
_REGEX_STRATEGIES: list[tuple] = [
    # Autores concatenados sin separador: "G. AadE. AakvaagB. Abbott"
    # (re.compile(r"(?<=[a-z])(?=[A-Z])"), "regex", r"(?<=[a-z])(?=[A-Z])"),
    # Autores separados por punto+espacio+mayúscula: "Doe J. Smith A."
    (re.compile(r"\.\s+(?=[A-Z])"), "regex", r"\.\s+(?=[A-Z])"),
]
CUSTOM_REGEX_FILE = Path(__file__).parent / "custom_regexes.json"

def _load_custom_regexes() -> list[dict[str, str]]:
    """
    Lee el catálogo global de regex aprobados (`custom_regexes.json`).

    Si no existe, el catálogo está vacío. Si existe pero está corrupto, nunca se ignora: se
    perdería el catálogo al guardar el próximo regex.

    Raises:
        ArtifactReadError: si el archivo no es JSON válido, no es una lista de `{"pattern": ...}`
            o algún patrón no compila. Hay que repararlo a mano.
    """
    if not CUSTOM_REGEX_FILE.exists():
        return []
    path = str(CUSTOM_REGEX_FILE)
    try:
        with open(CUSTOM_REGEX_FILE, "r", encoding="utf-8") as f:
            customs = json.load(f)
    except (OSError, ValueError) as exc:
        raise ArtifactReadError(path, "config", f"el catálogo de regex no es JSON válido: {exc}") from exc
    if not isinstance(customs, list) or not all(
        isinstance(c, dict) and isinstance(c.get("pattern"), str) for c in customs
    ):
        raise ArtifactReadError(path, "config", 'el catálogo de regex no es una lista de {"pattern": "..."}')
    for c in customs:
        try:
            re.compile(c["pattern"])
        except re.error as exc:
            raise ArtifactReadError(path, "config", f"el patrón {c['pattern']!r} no compila: {exc}") from exc
    return customs


def get_all_regex_strategies() -> list[tuple]:
    """Combina los regex hardcodeados con los aprobados dinámicamente por humanos."""
    strategies = list(_REGEX_STRATEGIES)
    for c in _load_custom_regexes():
        strategies.append((re.compile(c["pattern"]), "regex", c["pattern"]))
    return strategies


def is_known_regex(pattern: str) -> bool:
    """Verifica si un patrón ya está en nuestra base de conocimientos."""
    strategies = get_all_regex_strategies()
    return any(pattern == s[2] for s in strategies)


def save_custom_regex(pattern: str) -> None:
    """
    Guarda un regex aprobado por el humano para aprendizaje global.

    Si el catálogo no se puede leer, no se escribe nada (`ArtifactReadError`). La escritura es
    atómica: se escribe un archivo temporal y se reemplaza el catálogo de una vez.
    """
    if is_known_regex(pattern):
        return

    customs = _load_custom_regexes()
    customs.append({"pattern": pattern})

    fd, tmp_path = tempfile.mkstemp(dir=CUSTOM_REGEX_FILE.parent, prefix=".custom_regexes.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(customs, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, CUSTOM_REGEX_FILE)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


async def detect_separator(
    values: list[str], llm: Optional[BaseChatModel] = None, field_name: str = "author",
) -> dict[str, str]:
    """
    Fase 2a: elige el separador de una columna multivaluada entre los candidatos deterministas.

    Arma las opciones con hasta 5 celdas que tengan más de un valor (`rank_samples`), le muestra al
    LLM el antes y el después de cada una, y verifica la elegida contra la columna completa con la
    heurística de 3 señales (`evaluate_separator`).

    Args:
        values: Todos los valores de la columna multivaluada del CSV.
        llm: Modelo que supervisa la partición. Sin él se toma la primera opción que pasa la heurística.
        field_name: Campo genérico de la columna ("author" o "subject").

    Returns:
        Dict con:
          - "type":  "literal" | "regex" | "unknown"
          - "value": El separador o patrón detectado (vacío si "unknown")
          - "diagnosis": por qué falló el elegido, para la Fase 2b (solo si lo hubo)

    Raises:
        openai.OpenAIError: si fallan todos los proveedores de LLM (fatal, D15).
    """
    samples = separators.rank_samples(values)
    if not samples:
        return {"type": "unknown", "value": ""}

    candidates: list[tuple[SeparatorKind, str]] = [("literal", sep) for sep in separators.candidate_literals(samples)]
    # La base de regex aprobados es un JSON en disco: se lee en un hilo
    for _, kind, pattern in await asyncio.to_thread(get_all_regex_strategies):
        if any(separators.splits(sample, kind, pattern) for sample in samples):
            candidates.append((kind, pattern))
    if not candidates:
        return {"type": "unknown", "value": ""}

    if not llm:
        print("[detect_separator] Sin LLM proporcionado, tomando la primera opción válida.")
        for kind, separator in candidates:
            if separators.evaluate_separator(values, kind, separator, field_name).ok:
                return {"type": kind, "value": separator}
        return {"type": "unknown", "value": ""}

    # Supervisión con el LLM (Multiple Choice con Few-Shot y Chain-of-Thought)
    options = "\n\n".join(
        _format_separator_option(number, samples, kind, separator)
        for number, (kind, separator) in enumerate(candidates, start=1)
    )
    prompt = await asyncio.to_thread(
        load_agent_prompt, "separator_selector",
        samples="\n".join(f"{i}. {separators.truncate_text(sample)}" for i, sample in enumerate(samples, start=1)),
        options=options,
    )
    from langchain_core.messages import SystemMessage
    response = message_text((await llm.ainvoke([SystemMessage(content=prompt)])).content).strip()
    print(f"[detect_separator] LLM response:\n{response}")

    match = re.search(r"<answer>\s*(NINGUNA|\d+)\s*</answer>", response, re.IGNORECASE)
    answer = match.group(1).upper() if match else None
    if answer is None or not answer.isdigit() or not 1 <= int(answer) <= len(candidates):
        # La Fase 2b sigue buscando; si tampoco lo encuentra, decide el operador
        print(f"[detect_separator] El LLM no eligió una opción válida (respuesta: {answer}).")
        return {"type": "unknown", "value": ""}

    kind, separator = candidates[int(answer) - 1]
    evaluation = separators.evaluate_separator(values, kind, separator, field_name)
    if not evaluation.ok:
        diagnosis = separators.format_diagnosis(evaluation, kind, separator)
        print(f"[detect_separator] La opción {answer} no pasa la heurística:\n{diagnosis}")
        return {"type": "unknown", "value": "", "diagnosis": diagnosis}
    print(f"[detect_separator] LLM eligió OPCION {answer}: {separator!r}")
    return {"type": kind, "value": separator}


def _format_separator_option(number: int, samples: list[str], kind: SeparatorKind, separator: str) -> str:
    """Opción del prompt: el separador y cómo queda cada muestra."""
    lines = [f"OPCION {number} ({kind} {separator!r}):"]
    lines.extend(
        f"  {i}. {row['tokens']}"
        for i, row in enumerate(separators.before_after(samples, kind, separator), start=1)
    )
    return "\n".join(lines)


def read_column_values(csv_path: str, left: str) -> list[str]:
    """
    Todos los valores de las columnas de un `left` de config ("Col", "ColA+ColB" o "author*").

    Lee el CSV completo: las primeras filas pueden no tener ninguna celda con varios valores.
    Síncrona: se llama con `asyncio.to_thread`.
    """
    _, fieldnames, rows = _load_csv_rows(csv_path)
    columns = [
        name for name in fieldnames if name
        and any(fnmatch.fnmatch(name.lower(), part.strip().lower()) or name.lower() == part.strip().lower()
                for part in left.split("+") if part.strip())
    ]
    return [row[column].strip() for row in rows for column in columns if (row.get(column) or "").strip()]


def multi_value_columns(csv_path: str, mappings: list[dict[str, Any]]) -> list[tuple[str, str, list[str]]]:
    """
    Columnas mapeadas a `author` o `subject` con sus valores: `[(campo, left, valores)]`, `author` primero.
    """
    columns = [
        (m["replace"], m["left"], read_column_values(csv_path, m["left"]))
        for m in mappings if m.get("replace") in ("author", "subject") and m.get("left")
    ]
    return sorted((column for column in columns if column[2]), key=lambda column: column[0])


def evaluate_config_separator(csv_path: str, config_path: str) -> Optional[SeparatorEvaluation]:
    """
    Evalúa el separador de un config guardado sobre la primera columna multivalor de la fuente.

    Devuelve None si no hay nada que evaluar: ninguna celda tiene evidencia de varios valores, o el
    regex está en la base de regex aprobados por el operador.
    """
    with open(config_path, "r", encoding="utf-8") as f:
        mappings, settings = json.load(f)[:2]
    pattern = settings.get("separator_regex")
    if pattern and is_known_regex(pattern):
        return None
    for field_name, _, values in multi_value_columns(csv_path, mappings):
        if separators.strong_values(values):
            if pattern:
                return separators.evaluate_separator(values, "regex", pattern, field_name)
            literal = settings.get("original_separator") or separators.NO_SEPARATOR
            return separators.evaluate_separator(values, "literal", literal, field_name)
    return None


# ---------------------------------------------------------------------------
# Validación determinista del config generado (sin LLM)
# ---------------------------------------------------------------------------

async def _validate_config_deterministic(
    csv_path: str, config_path: str, n: int = 3
) -> dict[str, Any]:
    """
    Ejecuta el crosswalk sobre las primeras n filas y verifica deterministamente
    que las columnas críticas estén presentes en el output.

    También verifica el separador multivalor con la heurística de 3 señales de `separators.py`.

    Raises:
        CrosswalkApiError, httpx.HTTPError: si falla el servicio de crosswalk (no es un error del config).

    Args:
        csv_path:    Path al CSV fuente.
        config_path: Path al JSON de crosswalk config generado.
        n:           Cantidad de filas a usar en la validación.

    Returns:
        Dict con:
          - "ok":      bool — True si la validación pasó.
          - "columns": list[str] — columnas presentes en el output.
          - "missing": list[str] — columnas críticas ausentes.
          - "separator_ok": bool — True si el separador divide bien los valores de la fuente.
          - "message": str — resumen legible del resultado.
    """
    CRITICAL = ["id", "title", "author", "date", "type"]
    ENRICHABLE_GENERIC_FIELDS = {
        "type", "date", "author", "title", "issn", "citation", "subject", "description", "isbn"
    }

    result = await _create_validation_sample(csv_path, config_path, n=n)
    if not result:
        return {
            "ok": False,
            "columns": [],
            "missing": CRITICAL,
            "separator_ok": False,
            "message": (
                "ERROR: No se produjeron filas de salida. "
                "Verificá que los 'left' coincidan con los nombres de columna del CSV."
            ),
        }

    cols = list(result[0].keys())
    missing = [c for c in CRITICAL if c not in cols] # Columnas criticas ausentes

    # El separador se evalúa sobre la fuente con la semántica del motor, no sobre las 3 filas de la muestra
    evaluation = await asyncio.to_thread(evaluate_config_separator, csv_path, config_path)
    separator_ok = evaluation is None or evaluation.ok

    ok = not missing and separator_ok
    parts = [f"Columnas ({len(cols)}): {', '.join(cols)}"]
    if missing:
        parts.append(f"FALTAN columnas críticas: {', '.join(missing)}")
        enrichable_missing = [f for f in missing if f in ENRICHABLE_GENERIC_FIELDS]
        if enrichable_missing:
            parts.append(
                f"Tip: Si el CSV contiene una columna con DOI, podés usar la herramienta "
                f"'enrich_source_columns_from_doi' con target_fields={enrichable_missing} "
                f"para obtenerlos automáticamente desde Crossref antes de guardar los mappings."
            )
    if not separator_ok:
        failed = Counter(issue.signal for issue in evaluation.issues)
        parts.append(
            f"ADVERTENCIA: el separador no divide bien los valores en {evaluation.evaluated} celdas: {dict(failed)}"
        )
    if ok:
        parts.append("Validación OK.")

    return {
        "ok": ok,
        "columns": cols,
        "missing": missing,
        "separator_ok": separator_ok,
        "message": "\n".join(parts),
    }


# ---------------------------------------------------------------------------
# [Legado] Validación del separador multivalor con un LLM secundario
# ---------------------------------------------------------------------------

async def _validate_separator_with_llm(csv_path: str, config_path: str) -> str:
    """
    Valida la configuración del separador multivalor del crosswalk generado
    comparándola contra valores reales de las columnas author/subject del CSV
    fuente mediante un LLM especializado.

    Soporta tanto separadores literales (`original_separator`) como expresiones
    regulares (`separator_regex`, compatible con re.sub()).

    Args:
        csv_path: Path al CSV fuente.
        config_path: Path al JSON de crosswalk config generado.

    Returns:
        Análisis textual indicando si el separador es válido o proponiendo corrección.
    """
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        if not isinstance(cfg, list) or len(cfg) < 2:
            return "Error: The configuration JSON does not match the expected structure [mappings, settings]."

        mappings, settings = cfg[0], cfg[1]
        original_separator = settings.get("original_separator", "")
        separator_regex = settings.get("separator_regex", None)

        # Descripción legible del separador configurado
        if separator_regex:
            separator_config_description = (
                f"Configured separator type: REGEX (re.sub pattern)\n"
                f"Pattern: \"{separator_regex}\"\n"
                f"Fallback literal separator: \"{original_separator}\""
            )
        else:
            separator_config_description = (
                f"Configured separator type: LITERAL\n"
                f"Value: \"{original_separator}\""
            )

        # Identificar columnas mapeadas a 'author' o 'subject'
        target_fields = {"author", "subject"}
        multi_value_cols: list[str] = []
        for mapping in mappings:
            left = mapping.get("left", "")
            replace = mapping.get("replace", "")
            if replace in target_fields and left:
                multi_value_cols.extend([c.strip() for c in left.split("+")])

        if not multi_value_cols:
            return "No multi-value fields ('author' or 'subject') found in the mappings to validate."

        # Leer filas de muestra del CSV fuente
        head_rows = _read_csv_head(csv_path, n=5)
        if not head_rows:
            return "Error: Could not read sample rows from the source CSV file."

        # Recolectar valores de muestra para las columnas mapeadas
        samples_by_col: list[str] = []
        for col in set(multi_value_cols):
            matched_col = col if col in head_rows[0] else None
            if not matched_col:
                for actual_col in head_rows[0].keys():
                    if actual_col.lower() == col.lower():
                        matched_col = actual_col
                        break
            if matched_col:
                vals = []
                for row in head_rows:
                    val = row.get(matched_col, "").strip()
                    if val:
                        truncated = val[:80] + "..." if len(val) > 80 else val
                        vals.append(truncated)
                if vals:
                    samples_by_col.append(f"- Column '{matched_col}': {vals}")

        if not samples_by_col:
            return "No sample data found in the source CSV for mapped multi-value columns."

        # Invocar el LLM validador
        samples_text = "\n".join(samples_by_col)
        prompt = load_agent_prompt(
            "separator_validator",
            separator_config_description=separator_config_description,
            samples_text=samples_text,
        )
        validator_llm = FallbackLLM(
            groq_model=getattr(config, "SEARCHER_MODEL", "openai/gpt-oss-120b"),
            openrouter_model=getattr(config, "SEARCHER_MODEL", "openai/gpt-oss-120b"),
        ).resolve()
        response = await validator_llm.ainvoke(prompt)
        return message_text(response.content)

    except Exception as exc:
        return f"Error running separator validation: {repr(exc)}"


# ---------------------------------------------------------------------------
# Pre-enriquecimiento de columnas mediante Crossref
# ---------------------------------------------------------------------------

async def enrich_source_with_crossref_doi(
    csv_path: str,
    doi_column: str,
    target_fields: list[str] | str = "type",
    output_path: Optional[str] = None,
) -> tuple[list[str], str, dict[str, list[str]]]:
    """
    Enriquece un CSV fuente consultando Crossref vía los DOIs de la columna dada.
    Agrega una o más columnas 'inferred_<campo>' al CSV con los valores obtenidos.

    Args:
        csv_path: Ruta al CSV fuente original.
        doi_column: Nombre de la columna en el CSV que contiene los DOIs.
        target_fields: Campo o lista de campos destino a inferir (ej. 'type' o ['type', 'date']).
        output_path: Ruta del CSV resultante. Si es None, se genera augmented_<original>.csv.

    Returns:
        tuple (added_columns, output_csv_path, sample_values_by_field)
    """
    from core.clients.enrichers.crossref_enricher import CrossrefEnricher

    if isinstance(target_fields, str):
        fields = [target_fields]
    else:
        fields = list(target_fields)

    delimiter, fieldnames, rows = await asyncio.to_thread(_load_csv_rows, csv_path)

    # Identificar la columna de DOI de forma case-insensitive
    matched_col = None
    for col in fieldnames:
        if col.lower() == doi_column.lower():
            matched_col = col
            break

    if not matched_col:
        for col in fieldnames:
            if "doi" in col.lower():
                matched_col = col
                break

    if not matched_col:
        raise ValueError(f"Columna '{doi_column}' no encontrada en el CSV.")

    enricher = CrossrefEnricher()
    unique_dois = list({
        r[matched_col].strip() for r in rows if r.get(matched_col, "").strip()
    })

    doi_to_vals: dict[str, dict[str, str]] = {}

    # Hasta 5 consultas a Crossref a la vez (antes, un ThreadPoolExecutor de 5 hilos)
    semaphore = asyncio.Semaphore(5)

    async def _fetch(doi: str) -> tuple[str, dict[str, str]]:
        async with semaphore:
            try:
                data = await enricher.enrich_by_doi(doi, schema="generic")
                return doi, {f: str(data.get(f, "") or "") for f in fields}
            except Exception:
                return doi, {f: "" for f in fields}

    try:
        for doi, val_dict in await asyncio.gather(*(_fetch(doi) for doi in unique_dois)):
            doi_to_vals[doi] = val_dict
    finally:
        await enricher.aclose()

    added_columns: list[str] = []
    for f in fields:
        new_col = f"inferred_{f}"
        added_columns.append(new_col)
        if new_col not in fieldnames:
            fieldnames.append(new_col)

    sample_values_by_field: dict[str, list[str]] = {f: [] for f in fields}
    for r in rows:
        doi = r.get(matched_col, "").strip()
        field_vals = doi_to_vals.get(doi, {})
        for f in fields:
            inferred = field_vals.get(f, "")
            r[f"inferred_{f}"] = inferred
            samples = sample_values_by_field[f]
            if inferred and len(samples) < 5 and inferred not in samples:
                samples.append(inferred)

    if not output_path:
        base_dir = os.path.dirname(csv_path) or "."
        output_path = os.path.join(base_dir, f"augmented_{os.path.basename(csv_path)}")

    await asyncio.to_thread(_write_csv_rows, output_path, fieldnames, rows, delimiter)

    return added_columns, output_path, sample_values_by_field


def _load_csv_rows(csv_path: str) -> tuple[str, list[str], list[dict[str, str]]]:
    """Lee un CSV detectando el delimitador: `(delimitador, cabeceras, filas)`. Síncrona: se corre en un hilo."""
    import csv as _csv

    with open(csv_path, "r", encoding="utf-8") as f:
        sample = f.read(4096)
        f.seek(0)
        delimiter = detect_delimiter(sample)
        reader = _csv.DictReader(f, delimiter=delimiter)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    return delimiter, fieldnames, rows


def _write_csv_rows(output_path: str, fieldnames: list[str], rows: list[dict[str, str]], delimiter: str) -> None:
    """Escribe las filas en `output_path`, creando el directorio. Síncrona: se corre en un hilo."""
    import csv as _csv

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames, delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# Verificación de correspondencia de esquema (Drift Detection) y Reutilización
# ---------------------------------------------------------------------------

@dataclass
class DriftReport:
    """
    Reporte de correspondencia de esquema entre un archivo CSV y una configuración de crosswalk.
    """
    is_valid: bool
    missing_columns: list[str] = field(default_factory=list)
    unmapped_columns: list[str] = field(default_factory=list)
    message: str = ""


def _read_csv_headers(csv_path: str) -> list[str]:
    """
    Lee las cabeceras del CSV de entrada infiriendo automáticamente el dialecto.
    """
    import csv as _csv
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        reader = _csv.reader(f, delimiter=detect_delimiter(sample))
        first_row = next(reader, None)
        if not first_row:
            return []
        return [col.strip() for col in first_row if col is not None and col.strip()]


def validate_config_against_csv(csv_path: str, config_path: str) -> DriftReport:
    """
    Verifica la correspondencia entre las cabeceras del CSV fuente y los mapeos
    declarados en el crosswalk config JSON (Drift Detection).

    Reglas:
      - Lee las cabeceras del CSV de entrada.
      - Lee el JSON de crosswalk en config_path (la lista mappings es el elemento 0).
      - Valida todas las columnas 'left' no vacías, sean required o no: en source → generic
        ninguna es required (H6, D18), así que mirar solo esas no detectaría el drift. Un 'left'
        compuesto por '+' (ej: 'colA+colB') se considera satisfecho si al menos una de las
        alternativas está en el CSV. Si ninguna está, es una columna faltante ('missing_columns').
      - Detecta 'unmapped_columns': columnas presentes en el CSV que no están referenciadas
        en ningún 'left'.
      - is_valid es True si y solo si missing_columns está vacío.

    Args:
        csv_path: Ruta al archivo CSV fuente.
        config_path: Ruta al archivo JSON de crosswalk config.

    Returns:
        DriftReport con el estado de validación, columnas faltantes, columnas no mapeadas y mensaje.

    Raises:
        ArtifactReadError: si el config o el CSV no existen o no se pueden leer. El drift (columnas
            que faltan) es un resultado de la validación; un archivo ilegible no: el config se validó
            antes de guardarse y el CSV, al entrar (`ValidateInputCSVs`).
    """
    if not os.path.isfile(config_path):
        raise ArtifactReadError(config_path, "config", "el archivo no existe")
    if not os.path.isfile(csv_path):
        raise ArtifactReadError(csv_path, "csv", "el archivo no existe")

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as exc:
        raise ArtifactReadError(config_path, "config", f"no se pudo leer el JSON: {exc}") from exc
    if not isinstance(cfg, list) or not cfg or not isinstance(cfg[0], list):
        raise ArtifactReadError(config_path, "config", "la estructura no es [mappings, settings]")
    mappings = cfg[0]

    try:
        csv_columns = _read_csv_headers(csv_path)
    except (OSError, UnicodeDecodeError) as exc:
        raise ArtifactReadError(csv_path, "csv", str(exc)) from exc
    if not csv_columns:
        raise ArtifactReadError(csv_path, "csv", "el archivo está vacío o no tiene cabeceras")

    def _matches_candidate(candidate: str, available_cols: list[str]) -> bool:
        for c in available_cols:
            if c == candidate or ('*' in candidate and fnmatch.fnmatch(c, candidate)):
                return True
        return False

    missing_columns: list[str] = []
    all_mapped_parts: list[str] = []

    for m in mappings:
        if not isinstance(m, dict):
            continue
        left = m.get("left", "")
        if not left:
            continue

        parts = [p.strip() for p in left.split("+") if p.strip()]
        all_mapped_parts.extend(parts)

        satisfied = any(_matches_candidate(p, csv_columns) for p in parts)
        if not satisfied and left not in missing_columns:
            missing_columns.append(left)

    # Detectar 'unmapped_columns': columnas presentes en el CSV que no están referenciadas en ningún 'left'.
    unmapped_columns: list[str] = []
    for c in csv_columns:
        referenced = False
        for part in all_mapped_parts:
            if c == part or ('*' in part and fnmatch.fnmatch(c, part)):
                referenced = True
                break
        if not referenced and c not in unmapped_columns:
            unmapped_columns.append(c)

    is_valid = (len(missing_columns) == 0)

    if not is_valid:
        msg = f"Drift detectado: Faltan en el CSV columnas que usa el config: {', '.join(missing_columns)}."
        if unmapped_columns:
            msg += f" Columnas no mapeadas: {', '.join(unmapped_columns)}."
    elif unmapped_columns:
        msg = f"Configuración válida con advertencia de drift: Columnas no mapeadas en el CSV: {', '.join(unmapped_columns)}."
    else:
        msg = "Configuración válida: El esquema del CSV coincide plenamente con los mappings."

    return DriftReport(
        is_valid=is_valid,
        missing_columns=missing_columns,
        unmapped_columns=unmapped_columns,
        message=msg,
    )


def _disable_required(config_path: str) -> None:
    """
    Deja `required: false` en todos los mapeos de un config source → generic guardado.

    `required: true` hace que crosswalk descarte las filas con la celda vacía: se pierden en
    silencio y el genérico queda desalineado con la fuente. Los faltantes obligatorios los aparta
    `PreDedupSanitizer` en `pending_to_review.csv` (D18). Un JSON ilegible se deja como está: lo
    informa `validate_config_against_csv`.
    """
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        required = [m for m in cfg[0] if isinstance(m, dict) and m.get("required") not in (False, None, "", "false", "False")]
    except (OSError, ValueError, TypeError, LookupError):
        return
    if not required:
        return
    for mapping in required:
        mapping["required"] = False
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    logger.warning(
        "[get_existing_config] '%s' tenía %d mapeos con required=true: se pasaron a false para no descartar filas.",
        config_path, len(required),
    )


async def get_existing_config(state: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    Verifica si existe una configuración de crosswalk previa en disco para la fuente
    y valida correspondencia de esquema (Drift Detection) y funcionalidad determinista.

    Flujo:
      - Obtiene config_output_path = os.path.join(base_dir, f"crosswalk_config_{source_name}.json").
      - Si el archivo no existe, retorna None.
      - Ejecuta validate_config_against_csv(csv_path, config_output_path).
      - Si hay missing_columns: loguea advertencia/error de drift y retorna None
        (invalida la caché para forzar re-generación con LLM).
      - Si hay unmapped_columns: loguea advertencia detallada (logger.warning) indicando
        las columnas no mapeadas, pero continúa con la reutilización.
      - Ejecuta validación determinista obligatoria sobre el config cacheado:
        '_validate_config_deterministic(csv_path, config_output_path)'. Si la validación
        falla (ej. faltan columnas críticas 'id', 'title', etc. o falla el crosswalk),
        loguea advertencia y retorna None (invalida la caché para forzar re-generación).
        Si lo que falla es el servicio de crosswalk, la excepción se propaga: el config
        cacheado puede ser válido y no hay que regenerarlo (H6, D18).
      - Deja `required: false` en todos los mapeos del config (`_disable_required`).
      - Si todo es válido, retorna {"source_crosswalk_config": config_output_path}.

    Args:
        state: Estado del grafo con 'source_csv_path' y opcionalmente 'source_name'.

    Returns:
        Dict con {"source_crosswalk_config": config_output_path} si el config es válido,
        o None si se rechaza la caché.
    """
    csv_path = state.get("source_csv_path", "")
    source_name = state.get("source_name", "unknown")

    if not csv_path:
        logger.warning("[get_existing_config] 'source_csv_path' no fue provisto en el state.")
        return None

    base_dir = os.path.dirname(csv_path) or "."
    config_output_path = os.path.join(base_dir, f"crosswalk_config_{source_name}.json")

    if not await asyncio.to_thread(os.path.isfile, config_output_path):
        return None

    # 0. Un config anterior puede traer `required: true`, que descarta filas
    await asyncio.to_thread(_disable_required, config_output_path)

    # 1. Validación de Drift contra el esquema del CSV (lee ambos archivos)
    report = await asyncio.to_thread(validate_config_against_csv, csv_path, config_output_path)

    if report.missing_columns or not report.is_valid:
        logger.warning(
            f"[get_existing_config] Drift detectado en config existente '{config_output_path}': "
            f"Faltan columnas requeridas en '{csv_path}': {report.missing_columns}. "
            "Invalidando caché de crosswalk config para forzar re-generación con LLM."
        )
        return None

    if report.unmapped_columns:
        logger.warning(
            f"[get_existing_config] Advertencia de drift en config existente '{config_output_path}': "
            f"Columnas no mapeadas detectadas en '{csv_path}': {report.unmapped_columns}. "
            "Se continúa con la reutilización de la configuración existente."
        )

    # 2. Validación determinista obligatoria sobre el config cacheado
    validation = await _validate_config_deterministic(csv_path, config_output_path)
    if not validation.get("ok", False):
        logger.warning(
            f"[get_existing_config] Validación determinista fallida para '{config_output_path}' "
            f"con CSV '{csv_path}': {validation.get('message')}. "
            "Invalidando caché de crosswalk config para forzar re-generación con LLM."
        )
        return None

    logger.info(f"[get_existing_config] Configuración existente validada exitosamente: {config_output_path}")
    return {"source_crosswalk_config": config_output_path}
