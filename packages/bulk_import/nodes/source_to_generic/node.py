"""
Nodo agente para la generación del crosswalk config del repositorio origen.

Implementa el Paso 2a del pipeline aplicando el patrón Template Method mediante
SourceToGenericCrosswalkGenerator:
  - Fase 1: Mapeo asistido por LLM hacia los 12 campos estándar del deduplicador.
  - Fase 2: Detección de separador multivalor (candidatos deterministas + ReAct + HITL).
  - Fase 3: Construcción y serialización del archivo de configuración JSON.
  - Fase 4: Validación funcional determinista con CrosswalkClient y feedback para reintento.

Si el agente ReAct propone un regex desconocido, o si no se encuentra un separador
correcto, la generación se parte en tres nodos para que decida el operador:

  GenerateSourceCrosswalkConfig ──separador resuelto / sin multivaluados──→ MapSourceToGeneric
        └── separador a validar → SeparatorRegexReview (HITL) → FinalizeSourceCrosswalkConfig ─→ MapSourceToGeneric
                                          ▲                              │
                                          └── el reintento de la Fase 4 ─┘
                                              cambió author/subject

El separador nunca se resuelve en silencio con un valor por defecto: si la fuente
tiene autores mal separados, el Deduplicador compara mal todo el lote (D19).

Al reanudar un `interrupt()`, LangGraph re-ejecuta el nodo entero. Si las fases
1 y 2 (LLM, Crossref) estuvieran en el mismo nodo que el `interrupt()`, cada
reanudación podría proponer otro regex, o ninguno, y la respuesta del operador
se aplicaría a una pregunta que no vio o se descartaría (H3). Por eso el
borrador queda en el estado (`source_crosswalk_draft`) antes de preguntar.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any, Mapping, Optional

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool, BaseTool
from langchain_core.language_models.chat_models import BaseChatModel
from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field, field_validator

from packages.bulk_import.utils.config import config
from packages.bulk_import.utils.get_local_model import FallbackLLM
from packages.bulk_import.errors.artifacts import ArtifactReadError
from packages.bulk_import.errors.intent import CONTINUE, Intent
from packages.bulk_import.errors.profiles import get_profile, resolve_intent
from packages.bulk_import.errors.review import FunctionOption, HumanReview, OptionHandler
from packages.bulk_import.utils.hitl import CodeBlock, EvidenceBlock, HitlOption, HitlRequest, TableBlock, TextBlock
from packages.bulk_import.utils.llm_content import message_text
from packages.bulk_import.utils.prompt_loader import load_agent_prompt
from packages.bulk_import.nodes.crosswalk_base.models import CrosswalkColumnMapping
from packages.bulk_import.errors.report import build_error, report
from packages.bulk_import.nodes.crosswalk_base.base import BaseCrosswalkGenerator, CrosswalkConfigInvalidError
from packages.bulk_import.nodes.crosswalk_base.helpers import DiscardedMapping, build_mapping_entry, detect_delimiter
from packages.bulk_import.nodes.source_to_generic import separators
from packages.bulk_import.nodes.source_to_generic.helpers import (
    GENERIC_COLUMNS,
    _read_csv_head,
    _format_csv_head_for_prompt,
    _build_generic_columns_description,
    detect_separator,
    _validate_config_deterministic,
    enrich_source_with_crossref_doi,
    get_existing_config,
    is_known_regex,
    multi_value_columns,
    read_column_values,
    save_custom_regex,
)

logger = logging.getLogger(__name__)

# Alias para mantener retrocompatibilidad total con posibles imports externos
ColumnMapping = CrosswalkColumnMapping


# ---------------------------------------------------------------------------
# Utilidades internas de inspección de columnas
# ---------------------------------------------------------------------------

def _detect_file_delimiter(csv_path: str) -> str:
    """
    Detecta el delimitador de columnas del CSV (ver `detect_delimiter`).

    Raises:
        ArtifactReadError: si el CSV no se puede leer. No se asume "," en silencio.
    """
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            return detect_delimiter(f.read(4096))
    except (OSError, UnicodeDecodeError) as exc:
        raise ArtifactReadError(csv_path, "csv", str(exc)) from exc


def _find_column(name: str, row: dict) -> Optional[str]:
    """Busca una columna en un dict de forma case-insensitive."""
    if name in row:
        return name
    name_lower = name.lower()
    for key in row:
        if key.lower() == name_lower:
            return key
    return None


def _build_fallback_mappings(head_rows: list[dict]) -> list[dict]:
    """Genera mappings 1:1 de fallback cuando el LLM no produce resultado."""
    if not head_rows:
        return []
    return [
        build_mapping_entry(left=col, replace=col)
        for col in head_rows[0].keys()
    ]


# ---------------------------------------------------------------------------
# Fase 2b — Agente ReAct focalizado para inferencia de regex
# ---------------------------------------------------------------------------

_MAX_REACT_ITERATIONS = 5
_NO_PATTERN = "SIN_PATRON"
_NO_EVIDENCE = (
    "Resultado: SIN EVIDENCIA. Ninguna celda parece tener más de un valor: que el patrón las divida "
    f"no significa que sea correcto. Si cada celda tiene un solo valor, respondé {_NO_PATTERN}."
)
_NO_EVIDENCE_DOUBTFUL = (
    "Resultado: SIN EVIDENCIA. Hay celdas dudosas, pero ninguna tiene claramente varios valores. Proponé el "
    "patrón solo si cada parte es un valor completo (no el apellido por un lado y el nombre por otro): "
    f"lo confirma una persona. Si cada celda tiene un solo valor, respondé {_NO_PATTERN}."
)


def _clean_final_pattern(text: str) -> str:
    """
    Saca las comillas y el formato Markdown que envuelven la respuesta final del agente.

    La negrita (`**patrón**`) se puede sacar sin riesgo: ningún regex válido empieza con `**`.
    """
    quotes = "`'\" \n"
    pattern = text.strip(quotes)
    if len(pattern) > 4 and pattern.startswith("**") and pattern.endswith("**"):
        pattern = pattern[2:-2].strip(quotes)
    return pattern


async def _phase2b_react_regex(
    llm: BaseChatModel,
    csv_path: str,
    column: str,
    head_rows: list[dict],
    field_name: str = "author",
    diagnosis: str = "",
) -> Optional[str]:
    """
    Lanza un agente ReAct mínimo para inferir un regex separador cuando
    detect_separator() no encontró uno correcto.

    Cada patrón se prueba con la semántica del motor (`re.sub`) sobre toda la columna. Si el patrón
    final no compila o no pasa la heurística de 3 señales, el problema vuelve al agente como
    observación mientras queden iteraciones.

    Args:
        column: `left` de la columna (soporta 'ColA+ColB' y 'author*').
        head_rows: filas de muestra; se usan solo si la columna no tiene valores en el CSV.
        field_name: campo genérico de la columna ("author" o "subject").
        diagnosis: por qué falló el separador que se probó antes, si lo hubo.

    Si se agotan las iteraciones sin una respuesta final válida, se usa el último patrón que la
    herramienta marcó como CORRECTO: ya pasó la misma evaluación.

    Returns:
        El regex, o None si el agente no encontró ninguno que pase la heurística.
    """
    values = await asyncio.to_thread(read_column_values, csv_path, column) or [
        row.get(_find_column(column, row) or column, "") for row in head_rows
    ]
    samples = separators.rank_samples(values)
    last_correct: Optional[str] = None

    def check_pattern(pattern: str) -> tuple[bool, str]:
        """(es correcto, observación para el agente)."""
        nonlocal last_correct
        try:
            evaluation = separators.evaluate_separator(values, "regex", pattern, field_name)
        except re.error as exc:
            return False, f"Error: patrón regex inválido '{pattern}': {exc}"
        rows = separators.before_after(samples, "regex", pattern)
        lines = [f"Patrón: {pattern!r} | Columna: '{column}'", ""]
        for i, row in enumerate(rows, start=1):
            lines += [f"Muestra {i} — original : {row['original']}", f"Muestra {i} — separado ({len(row['tokens'])}): {row['tokens']}", ""]
        if not evaluation.evaluated:
            # La heurística no puede dar por bueno el patrón. Si al menos hay dudas se puede proponer:
            # un regex nuevo siempre lo confirma el operador
            ok = separators.has_doubt(values) and any(len(row["tokens"]) > 1 for row in rows)
            lines.append(_NO_EVIDENCE_DOUBTFUL if ok else _NO_EVIDENCE)
            return ok, "\n".join(lines)
        ok = evaluation.ok
        if ok:
            last_correct = pattern
        lines.append(separators.format_diagnosis(evaluation, "regex", pattern))
        lines.append("Resultado: CORRECTO" if ok else "Resultado: INCORRECTO, probá otro patrón")
        return ok, "\n".join(lines)

    @tool
    def test_regex_on_samples(pattern: str, column: str = "") -> str:
        """Testea un patrón regex contra la columna del CSV con la misma operación que usa el motor de crosswalk."""
        return check_pattern(pattern)[1]

    sub_llm = llm.bind_tools([test_regex_on_samples])
    react_prompt = await asyncio.to_thread(
        load_agent_prompt, "regex_react_agent",
        column=column,
        samples="\n".join(f"{i}. {separators.truncate_text(sample)}" for i, sample in enumerate(samples, start=1)),
        diagnosis=diagnosis or "(no se probó ningún separador todavía)",
    )
    sub_messages: list = [SystemMessage(content=react_prompt)]

    for _ in range(_MAX_REACT_ITERATIONS):
        response = await sub_llm.ainvoke(sub_messages)
        sub_messages.append(response)

        if not response.tool_calls:
            candidate = _clean_final_pattern(message_text(response.content))
            if not candidate or candidate == _NO_PATTERN:
                logger.info("[Fase 2b] El agente no encontró un patrón.")
                return None
            ok, observation = await asyncio.to_thread(check_pattern, candidate)
            logger.info(f"[Fase 2b] LLM propuso regex final {candidate!r}: {'aceptado' if ok else 'rechazado'}")
            if ok:
                return candidate
            sub_messages.append(HumanMessage(content=f"El patrón final no es válido:\n{observation}"))
            continue

        for tc in response.tool_calls:
            if tc["name"] == "test_regex_on_samples":
                # La tool es sync: `ainvoke` la corre en un hilo
                res = await test_regex_on_samples.ainvoke(tc["args"])
            else:
                res = f"Tool desconocida: {tc['name']}"
            sub_messages.append(ToolMessage(content=str(res), tool_call_id=tc["id"]))

    if last_correct:
        logger.warning(f"[Fase 2b] El agente agotó sus iteraciones: se usa el último patrón correcto, {last_correct!r}.")
        return last_correct
    logger.warning("[Fase 2b] El agente agotó sus iteraciones sin un patrón válido.")
    return None


# ---------------------------------------------------------------------------
# Implementación del Generador Template Method
# ---------------------------------------------------------------------------

def build_separator_settings(separator_info: dict[str, str], file_delimiter: str) -> dict[str, Any]:
    """Arma la sección de settings del config a partir del separador resuelto."""
    settings: dict[str, Any] = {
        "replace_separator": "|",
        "file_delimiter": file_delimiter,
    }
    if separator_info["type"] == "regex":
        settings["original_separator"] = "||"
        settings["separator_regex"] = separator_info["value"]
    else:
        settings["original_separator"] = separator_info.get("value") or "||"
    return settings


def _build_separator_review(regex: Optional[str], column: str, values: list[str], reason: str = "") -> dict[str, Any]:
    """
    Tema de SeparatorRegexReview: el regex propuesto y cómo separa las muestras, o solo las
    muestras sin separar si no hay propuesta.
    """
    samples = separators.rank_samples(values)
    rows = (
        separators.before_after(samples, "regex", regex) if regex
        else [{"original": separators.truncate_text(sample), "tokens": []} for sample in samples]
    )
    return {"proposed_regex": regex, "column": column, "samples": rows, "reason": reason}


class SourceToGenericCrosswalkGenerator(BaseCrosswalkGenerator):
    """
    Generador de crosswalk hacia el esquema genérico (Paso 2a).
    Especializa BaseCrosswalkGenerator con la detección de separadores de la fuente
    y la validación funcional contra la API de Crosswalk.
    """

    max_llm_iterations = 3

    async def get_existing_config(self, state: dict[str, Any]) -> Optional[dict[str, Any]]:
        return await get_existing_config(state)

    def prepare_context(self, state: dict[str, Any]) -> dict[str, Any]:
        csv_path = state["source_csv_path"]
        source_name = state.get("source_name", "unknown")
        base_dir = os.path.dirname(csv_path) or "."
        config_output_path = os.path.join(base_dir, f"crosswalk_config_{source_name}.json")

        file_delimiter = _detect_file_delimiter(csv_path)
        head_rows = _read_csv_head(csv_path, n=5)
        columns = list(head_rows[0].keys()) if head_rows else []
        csv_head_text = _format_csv_head_for_prompt(head_rows)

        return {
            "state": state,
            "csv_path": csv_path,
            "source_name": source_name,
            "base_dir": base_dir,
            "output_config_path": config_output_path,
            "file_delimiter": file_delimiter,
            "head_rows": head_rows,
            "columns": columns,
            "csv_head_text": csv_head_text,
            "augmented_path": None,
        }

    def get_extra_tools(self, context: dict[str, Any]) -> list[BaseTool]:
        base_dir = context["base_dir"]
        source_name = context["source_name"]
        state = context["state"]

        @tool
        async def enrich_source_columns_from_doi(
            doi_column: str,
            target_fields: list[str],
        ) -> str:
            """
            Consulta Crossref utilizando los DOIs de la columna especificada para obtener
            uno o varios metadatos genéricos faltantes (ej: 'type', 'date', 'author', 'citation', 'issn')
            y añade las columnas correspondientes ('inferred_<campo>') al CSV fuente.

            Args:
                doi_column: Nombre exacto de la columna en el CSV que contiene los DOIs (ej: 'DOI').
                target_fields: Lista de nombres de campos genéricos destino a inferir (ej: ['type'], ['type', 'date']).

            Returns:
                Confirmación detallando las nuevas columnas disponibles en el CSV para mapear.
            """
            try:
                out_path = os.path.join(base_dir, f"augmented_{source_name}.csv")
                fields_list = [target_fields] if isinstance(target_fields, str) else list(target_fields)
                added_cols, aug_path, samples_by_field = await enrich_source_with_crossref_doi(
                    csv_path=context["csv_path"],
                    doi_column=doi_column,
                    target_fields=fields_list,
                    output_path=out_path,
                )
                context["csv_path"] = aug_path
                context["augmented_path"] = aug_path
                state["source_csv_path"] = aug_path
                context["head_rows"] = await asyncio.to_thread(_read_csv_head, aug_path, n=5)
                context["columns"] = list(context["head_rows"][0].keys()) if context["head_rows"] else []
                context["csv_head_text"] = _format_csv_head_for_prompt(context["head_rows"])
                logger.info(f"[Fase 1] Pre-enriquecimiento exitoso con Crossref. Columnas añadidas: {added_cols}")
                mapping_tips = [
                    f"left='{col}', replace='{f}'"
                    for col, f in zip(added_cols, fields_list)
                ]
                return (
                    f"Éxito: Se consultó Crossref vía '{doi_column}' y se generaron las columnas: {', '.join(added_cols)} "
                    f"en el CSV. Muestras obtenidas: {samples_by_field}. "
                    f"Ahora DEBES incluir en save_column_mappings los mapeos: {'; '.join(mapping_tips)}."
                )
            except Exception as exc:
                logger.warning(f"[Fase 1] Error en enrich_source_columns_from_doi: {exc}")
                return f"Error consultando Crossref: {exc}"

        return [enrich_source_columns_from_doi]

    def build_prompt(
        self,
        context: dict[str, Any],
        remaining_columns: list[str],
        feedback: Optional[str] = None,
    ) -> str:
        generic_desc = _build_generic_columns_description()
        system_prompt = load_agent_prompt(
            "crosswalk_agent",
            generic_desc=generic_desc,
            csv_head=context["csv_head_text"],
        )
        if feedback:
            system_prompt += (
                f"\n\n--- FEEDBACK DE VALIDACIÓN ANTERIOR ---\n{feedback}\n"
                f"Corregí los mapeos considerando este feedback."
            )
        return system_prompt

    def validate_mappings(
        self,
        raw_mappings: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        # Guardrail Nivel 3 (en memoria): Sintáctico base + restricción al esquema genérico
        base_validated = super().validate_mappings(raw_mappings, context)
        allowed_generic = set(GENERIC_COLUMNS.keys())
        validated = []
        for m in base_validated:
            rep = m.get("replace", "").strip()
            if rep in allowed_generic:
                validated.append(m)
            else:
                logger.warning(
                    "[SourceToGeneric Guardrail] Campo '%s' no pertenece al esquema genérico permitido. Mapeo descartado.",
                    rep,
                )
                context["discarded_mappings"].append(
                    DiscardedMapping(m["left"], rep, "el campo no pertenece al esquema genérico")
                )

        if not validated:
            logger.warning("[Fase 1] Fallback: usando mapeo 1:1")
            return _build_fallback_mappings(context["head_rows"])
        return validated

    def frozen_mappings(self, mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Los mapeos 1:1 del fallback apuntan a columnas que no son del esquema genérico: no se conservan
        return [m for m in mappings if m.get("replace") in GENERIC_COLUMNS]

    async def retry_draft(
        self, draft: dict[str, Any], val_result: dict[str, Any], context: dict[str, Any],
    ) -> dict[str, Any]:
        """Si el reintento cambió la columna de autores o de temas, el separador se vuelve a resolver (Fase 2)."""
        retried = await super().retry_draft(draft, val_result, context)
        if _multi_value_lefts(retried["mappings"]) != _multi_value_lefts(draft["mappings"]):
            logger.info("[Fase 4] Cambió la columna de autores o de temas: se recalcula el separador")
            context["separator_review"] = None
            retried["settings"] = await self.resolve_separator_settings(retried["mappings"], context)
            retried["regex_to_save"] = None
        return retried

    def pending_draft(self, draft: dict[str, Any], context: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Borrador para SeparatorRegexReview si el separador necesita la validación del operador."""
        if not context.get("separator_review"):
            return None
        return {
            "source_crosswalk_draft": {
                **draft,
                "augmented_path": context["augmented_path"],
                "separator_review": context["separator_review"],
            },
        }

    async def resolve_separator_settings(
        self,
        mappings: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Fase 2: candidatos deterministas supervisados por el LLM (2a) y agente ReAct (2b).

        Un regex nuevo, o no encontrar ningún separador correcto, deja en
        `context["separator_review"]` lo que SeparatorRegexReview le muestra al operador.
        Nunca se asume un separador por defecto sin avisar (D19).
        """
        file_delimiter = context["file_delimiter"]
        columns = await asyncio.to_thread(multi_value_columns, context["csv_path"], mappings)
        target = _column_to_separate(columns)
        if target is None:
            logger.info("[Fase 2] Ninguna celda de author/subject parece tener más de un valor: no hace falta separador")
            return build_separator_settings({"type": "literal", "value": separators.NO_SEPARATOR}, file_delimiter)

        field_name, left, values = target
        logger.info(f"[Fase 2a] Analizando {len(values)} valores de '{left}' ({field_name})")
        llm = FallbackLLM(groq_model=config.CROSSWALK_MODEL, openrouter_model=config.CROSSWALK_MODEL).resolve()
        separator_info = await detect_separator(values, llm, field_name)
        logger.info(f"[Fase 2a] Resultado: type={separator_info['type']!r}, value={separator_info['value']!r}")

        # Fase 2b: ReAct focalizado si ningún candidato sirve
        if separator_info["type"] == "unknown":
            logger.info("[Fase 2b] Lanzando agente ReAct para inferencia de regex")
            detected_regex = await _phase2b_react_regex(
                llm=llm,
                csv_path=context["csv_path"],
                column=left,
                head_rows=context["head_rows"],
                field_name=field_name,
                diagnosis=separator_info.get("diagnosis", ""),
            )
            separator_info = {"type": "regex", "value": detected_regex} if detected_regex else {
                "type": "literal", "value": separators.NO_SEPARATOR,
            }
            if detected_regex and await asyncio.to_thread(is_known_regex, detected_regex):
                logger.info(f"[Fase 2b] Regex aprobado (ya conocido): {detected_regex!r}")
            else:
                logger.info("[HITL] El separador queda pendiente de validación humana.")
                context["separator_review"] = _build_separator_review(
                    detected_regex, left, values,
                    reason="" if detected_regex else "El agente no encontró un separador que divida bien los valores.",
                )

        _warn_uncovered_columns(columns, target, separator_info)
        if field_name != "author" and not context.get("separator_review"):
            context["separator_review"] = _review_unseparated_authors(columns, left, separator_info)
        return build_separator_settings(separator_info, file_delimiter)

    def restore_context(self, state: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
        """Reconstruye el contexto de un borrador guardado (CSV aumentado incluido)."""
        augmented_path = draft.get("augmented_path")
        context = self.prepare_context({**state, "source_csv_path": augmented_path or state["source_csv_path"]})
        context["augmented_path"] = augmented_path
        return context

    async def post_validate(self, config_path: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Fase 4: Validación funcional determinista (sin LLM) con CrosswalkClient."""
        csv_path = context["csv_path"]
        logger.info("[generate_source_crosswalk_config] Fase 4: validación determinista")
        # Si falla el servicio de crosswalk la excepción se propaga: el LLM no puede arreglarlo (D18)
        validation = await _validate_config_deterministic(csv_path, config_path)
        logger.info(f"[Fase 4] {validation['message']}")

        if not validation["ok"]:
            if validation.get("missing"):
                feedback = (
                    "Validación fallida. Faltan las siguientes columnas críticas en el resultado: "
                    f"{', '.join(validation['missing'])}.\n"
                    f"Mensaje detallado del sistema:\n{validation['message']}"
                )
                logger.info("[Fase 4] Validación determinista solicitando reintento con feedback")
                return {"ok": False, "retry_feedback": feedback, "missing": list(validation["missing"])}
            else:
                # La Fase 2 ya evaluó el separador con la misma heurística: si llega acá es porque lo
                # eligió el operador, y su decisión vale más que la heurística
                logger.warning("[Fase 4] %s", validation["message"])
                return {"ok": False}

        logger.info("[generate_source_crosswalk_config] Fase 4: validación determinista completada exitosamente")
        return {"ok": True}

    def build_result(self, config_path: str, context: dict[str, Any]) -> dict[str, Any]:
        res = {"source_crosswalk_config": config_path}
        if context.get("augmented_path"):
            res["source_csv_path"] = context["augmented_path"]
        return res


def _multi_value_lefts(mappings: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Columnas mapeadas a author y subject: de ellas depende el separador."""
    return {(m["replace"], m["left"]) for m in mappings if m.get("replace") in ("author", "subject")}


def _column_to_separate(columns: list[tuple[str, str, list[str]]]) -> Optional[tuple[str, str, list[str]]]:
    """
    Columna con la que se resuelve el separador (el config admite uno solo), o None si ninguna
    celda parece tener más de un valor.

    Primero una con evidencia clara, `author` antes que `subject`. Si no hay, una columna de autores
    con dudas: la resuelve el LLM o el operador, no se asume que cada celda tiene un solo autor.
    """
    for column in columns:
        if separators.strong_values(column[2]):
            return column
    return next((c for c in columns if c[0] == "author" and separators.has_doubt(c[2])), None)


def _review_unseparated_authors(
    columns: list[tuple[str, str, list[str]]], resolved_left: str, separator_info: dict[str, str],
) -> Optional[dict[str, Any]]:
    """
    Revisión del operador si el separador de los temas no divide una columna de autores con dudas.

    El config admite un solo separador: sin esta pregunta, unos temas bien separados ocultarían que
    los autores podrían estar juntos (D19).
    """
    kind, separator = separator_info["type"], separator_info["value"]
    for field_name, left, values in columns:
        if field_name != "author" or not separators.has_doubt(values):
            continue
        if any(separators.splits(value, kind, separator) for value in values):
            continue
        return _build_separator_review(
            separator if kind == "regex" else None, left, values,
            reason=(
                f"El separador {separator!r} ({kind}) divide bien los temas ('{resolved_left}'), pero no los autores "
                f"de '{left}', y algunas celdas podrían tener más de uno. El config admite un solo separador: si cada "
                "celda tiene un autor, confirmá el de los temas; si no, indicá uno que sirva para las dos columnas."
            ),
        )
    return None


def _warn_uncovered_columns(
    columns: list[tuple[str, str, list[str]]], target: tuple[str, str, list[str]], separator_info: dict[str, str],
) -> None:
    """Avisa si el separador elegido para una columna no sirve para otra (p. ej. temas separados distinto)."""
    for field_name, left, values in columns:
        if left == target[1]:
            continue
        if not separators.evaluate_separator(values, separator_info["type"], separator_info["value"], field_name).ok:
            logger.warning(
                "[Fase 2] El separador %r de '%s' no divide bien los valores de '%s' (%s): el config admite uno solo.",
                separator_info["value"], target[1], left, field_name,
            )


# ---------------------------------------------------------------------------
# Definición del nodo
# ---------------------------------------------------------------------------

@traceable(name="generate_source_crosswalk_config", run_type="tool")
async def generate_source_crosswalk_config(state: dict[str, Any]) -> dict[str, Any]:
    """
    Paso 2a (agente) — Genera el crosswalk config en cuatro fases:
    mapping LLM → detección Python → construcción config → validación determinista.

    Returns:
        dict con source_crosswalk_config actualizado (path al JSON generado), o
        `source_crosswalk_draft` si el separador requiere validación humana. Sin
        pendientes, `source_crosswalk_draft` queda en None: un reintento desde
        `ErrorReview` puede traer el borrador de la corrida anterior.
        No llama a `interrupt()` (H3).
    """
    generator = SourceToGenericCrosswalkGenerator()
    existing = await generator.get_existing_config(state)
    if existing:
        return {**existing, "source_crosswalk_draft": None}

    context = await asyncio.to_thread(generator.prepare_context, state)
    draft = await generator.draft_config(context)
    if pending := generator.pending_draft(draft, context):
        return pending
    return {
        "source_crosswalk_draft": None,
        **(await _finalize_or_report(generator, draft, context, "GenerateSourceCrosswalkConfig")),
    }


async def _finalize_or_report(
    generator: "SourceToGenericCrosswalkGenerator",
    draft: dict[str, Any],
    context: dict[str, Any],
    node: str,
) -> dict[str, Any]:
    """
    Guarda y valida el config. Si sigue inválido, deja `CROSSWALK_CONFIG_INVALID` abierto (va a
    `ErrorReview`). Puede devolver un `source_crosswalk_draft` si el reintento cambió el separador.
    """
    try:
        return await generator.finalize_config(draft, context)
    except CrosswalkConfigInvalidError as exc:
        logger.error("[%s] %s", node, exc)
        return report(build_error(
            "CROSSWALK_CONFIG_INVALID", node, str(exc),
            config_path=exc.config_path, missing_columns=exc.missing_columns, attempts=exc.attempts,
        ))


class RegexFields(BaseModel):
    """Campos de la opción `edit` de SeparatorRegexReview."""

    model_config = ConfigDict(extra="forbid")

    regex: str = Field(min_length=1, title="Regex del separador")

    @field_validator("regex")
    @classmethod
    def _must_compile(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"El regex no compila: {exc}") from exc
        return value


class LiteralFields(BaseModel):
    """Campos de la opción `literal` de SeparatorRegexReview."""

    model_config = ConfigDict(extra="forbid")

    separator: str = Field(min_length=1, title="Separador literal (por ejemplo: ; o %)")


class SeparatorSample(BaseModel):
    """Un valor de muestra y cómo lo separa el regex propuesto (sin `tokens` si no hay propuesta)."""

    original: str
    tokens: list[str]


class SeparatorReview(BaseModel):
    """Tema de SeparatorRegexReview: las muestras y, si lo hay, el regex que propuso el agente (D26)."""

    proposed_regex: Optional[str] = None
    column: str
    samples: list[SeparatorSample] = Field(default_factory=list)
    reason: str = ""


def _choose_separator(option_id: str):
    """`apply` de una opción de SeparatorRegexReview: fija el separador final en el borrador."""
    def apply(review: SeparatorReview, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        draft = state["source_crosswalk_draft"]
        regex = {"accept": review.proposed_regex, "edit": values.get("regex")}.get(option_id)
        separator_info = {"type": "regex", "value": regex} if regex else {
            "type": "literal", "value": values.get("separator") or separators.NO_SEPARATOR,
        }
        logger.info(f"[Fase 2b] Separador final tras HITL: {separator_info}")
        settings = build_separator_settings(separator_info, draft["settings"]["file_delimiter"])
        return {"source_crosswalk_draft": {
            # Solo los regex van a la base global, y recién cuando el config pasa la validación
            **draft, "settings": settings, "separator_review": None, "regex_to_save": regex,
        }}

    return apply


class SeparatorRegexReview(HumanReview[SeparatorReview]):
    """
    HITL: el operador valida el regex del separador que propuso el agente, o indica el separador
    si el agente no encontró ninguno.

    La propuesta se lee del borrador guardado en el estado, así que la que se
    aplica es siempre la que vio el operador. Respuestas aceptadas en
    `Command(resume=...)` (contrato de packages/bulk_import/utils/hitl.py), todas con intención
    CONTINUE → FinalizeSourceCrosswalkConfig:
      - {"option_id": "accept"}: se usa el regex propuesto (solo si hay propuesta).
      - {"option_id": "edit", "values": {"regex": "<regex>"}}: se usa el regex del operador.
      - {"option_id": "literal", "values": {"separator": "<texto>"}}: se usa un separador literal.
      - {"option_id": "reject"}: cada celda tiene un solo valor; no se separa (literal '||').

    Un regex aceptado o editado se guarda en la base global de regex conocidos cuando
    FinalizeSourceCrosswalkConfig valida el config.
    """

    def __init__(self) -> None:
        super().__init__("SeparatorRegexReview")
        self._handlers: list[OptionHandler[SeparatorReview]] = [
            FunctionOption(
                HitlOption(id="accept", label="Usar el regex propuesto", intent="primary"), _choose_separator("accept"),
                available=lambda review, state: review.proposed_regex is not None,
            ),
            FunctionOption(HitlOption(id="edit", label="Usar otro regex", fields=RegexFields), _choose_separator("edit")),
            FunctionOption(
                HitlOption(id="literal", label="Usar un separador literal", fields=LiteralFields),
                _choose_separator("literal"),
            ),
            FunctionOption(
                HitlOption(
                    id="reject", label="No separar los valores",
                    description="Cada celda tiene un solo valor (se usa el separador literal '||').",
                ),
                _choose_separator("reject"),
            ),
        ]

    def subject(self, state: Mapping[str, Any]) -> SeparatorReview:
        return SeparatorReview.model_validate(state["source_crosswalk_draft"]["separator_review"])

    def request(self, subject: SeparatorReview, state: Mapping[str, Any], options: list[HitlOption]) -> HitlRequest:
        return build_regex_review_request(subject, options)

    def handlers(self, subject: SeparatorReview, state: Mapping[str, Any]) -> list[OptionHandler[SeparatorReview]]:
        return self._handlers

    def intent(self, option_id: str, subject: SeparatorReview) -> Intent:
        return CONTINUE

    def resolve(self, intent: Intent, state: Mapping[str, Any]) -> str:
        return resolve_intent(self.node_name, intent)

    def destinations(self) -> tuple[str, ...]:
        return (get_profile(self.node_name).continue_to,)


review_separator_regex = SeparatorRegexReview()


def build_regex_review_request(review: SeparatorReview, options: list[HitlOption]) -> HitlRequest:
    """Arma la pregunta de SeparatorRegexReview a partir de la propuesta guardada."""
    if review.proposed_regex:
        summary = (
            f"El agente propuso un regex desconocido para separar los valores de la columna "
            f"'{review.column}'. Revisá cómo separa las muestras."
        )
        evidence: list[EvidenceBlock] = [
            CodeBlock(title="Regex propuesto", code=review.proposed_regex, language="regex"),
            TableBlock(
                title="Muestras separadas con el regex",
                columns=["Valor original", "Valores separados"],
                rows=[[sample.original, " | ".join(sample.tokens)] for sample in review.samples],
            ),
        ]
        if review.reason:
            evidence.insert(0, TextBlock(title="Motivo", text=review.reason))
    else:
        summary = (
            f"No se pudo determinar cómo se separan los valores de la columna '{review.column}'. "
            "Indicá el separador, o que cada celda tiene un solo valor."
        )
        evidence = [
            TextBlock(title="Motivo", text=review.reason or "No hay una propuesta del agente."),
            TableBlock(
                title="Muestras de la columna", columns=["Valor original"],
                rows=[[sample.original] for sample in review.samples],
            ),
        ]
    return HitlRequest(
        kind="validate_regex",
        node="SeparatorRegexReview",
        title="Validar el separador de valores múltiples",
        summary=summary,
        severity="warning",
        evidence=evidence,
        options=options,
    )


@traceable(name="FinalizeSourceCrosswalkConfig", run_type="tool")
async def finalize_source_crosswalk_config(state: dict[str, Any]) -> dict[str, Any]:
    """
    Paso 1b — Guarda y valida el config a partir del borrador de GenerateSourceCrosswalkConfig.

    Si no hay borrador (el config ya se generó en el paso anterior), no hace nada.
    En la ejecución paso a paso (`run_pipeline_until_step`) no hay HITL: si la
    propuesta sigue pendiente, se usa el separador propuesto sin guardarlo en la base
    global de regex conocidos.

    Si la validación falla y el reintento cambia la columna de autores o de temas, puede
    devolver otro borrador pendiente: el router lo lleva de nuevo a SeparatorRegexReview.
    """
    draft = state.get("source_crosswalk_draft")
    if not draft:
        return {}
    if draft.get("separator_review"):
        logger.warning(
            "[FinalizeSourceCrosswalkConfig] Separador sin validación humana (propuesta: %r): se usa sin guardarlo.",
            draft["separator_review"]["proposed_regex"],
        )

    generator = SourceToGenericCrosswalkGenerator()
    context = await asyncio.to_thread(generator.restore_context, state, draft)
    result = await _finalize_or_report(generator, draft, context, "FinalizeSourceCrosswalkConfig")
    if draft.get("regex_to_save") and _uses_regex(result, draft["regex_to_save"]):
        await asyncio.to_thread(save_custom_regex, draft["regex_to_save"])
    return {"source_crosswalk_draft": None, **result}


def _uses_regex(result: dict[str, Any], pattern: str) -> bool:
    """True si el config quedó validado con ese regex (el reintento de la Fase 4 puede haberlo cambiado)."""
    config_path = result.get("source_crosswalk_config")
    if not config_path:
        return False
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)[1].get("separator_regex") == pattern
