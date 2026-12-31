"""
Clase base abstracta con el patrón Template Method para generadores de crosswalk.

Los pasos que hacen I/O (LLM, servicio de crosswalk, AIRA) son async:
`generate_config`, `draft_config`, `finalize_config`, `execute_llm_mapping` y
los hooks `get_existing_config`, `resolve_separator_settings` y `post_validate`.
Los pasos locales siguen siendo síncronos, pero los que tocan archivos
(`prepare_context`, `map_deterministic`, `build_prompt`, `save_config_file`) se
llaman con `asyncio.to_thread` para no bloquear el event loop.
"""

import asyncio
from abc import ABC, abstractmethod
import logging
from typing import Any, Optional, Sequence

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.tools import tool, BaseTool
from langsmith import traceable
from pydantic import ValidationError

from packages.bulk_import.utils.config import config
from packages.bulk_import.utils.get_local_model import FallbackLLM
from packages.bulk_import.nodes.crosswalk_base.models import CrosswalkColumnMapping
from packages.bulk_import.nodes.crosswalk_base.helpers import (
    DiscardedMapping,
    columns_of_left,
    save_crosswalk_config_json,
    validate_column_mappings_base,
)

logger = logging.getLogger(__name__)


class CrosswalkConfigInvalidError(Exception):
    """
    El config generado sigue sin pasar la validación funcional (faltan columnas críticas)
    después del reintento con feedback. Los nodos lo reportan como `CROSSWALK_CONFIG_INVALID`.
    """

    def __init__(self, config_path: str, missing_columns: list[str], attempts: int) -> None:
        super().__init__(
            f"El config de crosswalk '{config_path}' sigue sin columnas críticas después de "
            f"{attempts} validación(es): {', '.join(missing_columns) or 'sin detalle'}."
        )
        self.config_path = config_path
        self.missing_columns = missing_columns
        self.attempts = attempts


class BaseCrosswalkGenerator(ABC):
    """
    Template Method para la generación de archivos de configuración de crosswalk.

    Define el flujo algorítmico coordinando:
      1. Verificación de caché/reuso de configuraciones preexistentes.
      2. Preparación del contexto (cabeceras, muestras, paths).
      3. Mapeo determinista inicial (Nivel 1).
      4. Mapeo semántico con LLM para columnas remanentes (Nivel 2).
      5. Guardrail estático en memoria sobre las propuestas del LLM (Nivel 3).
      6. Fusión ordenada de mapeos.
      7. Resolución de separadores y opciones del archivo.
      8. Persistencia de la configuración en formato JSON.
      9. Validación funcional post-guardado con soporte de reintento con feedback (Hook).
      10. Retorno del estado actualizado para LangGraph.
    """

    max_llm_iterations: int = 4
    # Si True, cuando el Nivel 3 descarta mapeos se le pide al LLM que los corrija (un solo reintento)
    retry_discarded: bool = False

    async def generate_config(self, state: dict[str, Any]) -> dict[str, Any]:
        """
        Método plantilla que orquesta la generación de la configuración.

        Se divide en dos tramos, `draft_config` y `finalize_config`, para que una
        subclase pueda pausar entre ambos con un nodo HITL: así lo no determinista
        (LLM) queda en el checkpoint antes de preguntar (H3).
        """
        # 1. Comprobar si ya existe un config utilizable
        existing = await self.get_existing_config(state)
        if existing:
            return existing

        # 2. Preparar el contexto de ejecución
        context = await asyncio.to_thread(self.prepare_context, state)

        draft = await self.draft_config(context)
        return await self.finalize_config(draft, context)

    async def draft_config(self, context: dict[str, Any]) -> dict[str, Any]:
        """
        Pasos 3 a 7: mapeos y separadores.

        Devuelve un borrador JSON-serializable, apto para guardarse en el estado:
        {"det_mappings", "mappings", "remaining_cols", "settings", "discarded"}.
        """
        # 3. Mapeo determinista (Nivel 1)
        det_mappings, remaining_cols = await asyncio.to_thread(self.map_deterministic, context)

        # 4. Mapeo con LLM (Nivel 2) si hay columnas remanentes
        llm_mappings: list[dict[str, Any]] = []
        if remaining_cols:
            # 5. Guardrail estático en memoria (Nivel 3)
            llm_mappings = await self.map_with_llm(context, remaining_cols)

        # 6. Fusión de mapeos
        all_mappings = self.merge_mappings(det_mappings, llm_mappings, context)

        # 7. Resolución de separadores y delimitadores
        settings = await self.resolve_separator_settings(all_mappings, context)

        return {
            "det_mappings": det_mappings,
            "mappings": all_mappings,
            "remaining_cols": remaining_cols,
            "settings": settings,
            # Motivos de los descartes del Nivel 3: el reintento los usa aunque haya un HITL en el medio
            "discarded": [str(item) for item in context.get("discarded_mappings", [])],
        }

    async def map_with_llm(self, context: dict[str, Any], remaining_cols: list[str]) -> list[dict[str, Any]]:
        """
        Niveles 2 y 3: mapeo del LLM y guardrail.

        Con `retry_discarded`, si el guardrail descarta mapeos hace un reintento: conserva los
        válidos y le dice al LLM exactamente qué propuso mal y por qué. Lo que siga mal después se
        descarta (queda en `context["discarded_mappings"]`).
        """
        mappings = self._validate_proposal(await self.execute_llm_mapping(context, remaining_cols), context)
        discarded: list[DiscardedMapping] = context["discarded_mappings"]
        if not (self.retry_discarded and discarded):
            return mappings

        pending = _without_mapped(remaining_cols, mappings)
        logger.info("[%s] Reintento por %d mapeos descartados.", self.__class__.__name__, len(discarded))
        feedback = "El validador descartó mapeos de tu propuesta anterior." + describe_previous_attempt(
            mappings, discarded, context,
        )
        retry = self._validate_proposal(
            await self.execute_llm_mapping(context, pending or remaining_cols, feedback=feedback), context,
        )
        return _merge_frozen(mappings, retry)

    def _validate_proposal(self, raw_mappings: list[dict[str, Any]], context: dict[str, Any]) -> list[dict[str, Any]]:
        """`validate_mappings` con la lista de descartes de esta propuesta en `context["discarded_mappings"]`."""
        context["discarded_mappings"] = []
        return self.validate_mappings(raw_mappings, context)

    async def finalize_config(self, draft: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        """
        Pasos 8 a 10: guardado, validación funcional (con un reintento) y resultado.

        Si la validación falla por columnas críticas, se reintenta el mapeo conservando los mapeos
        válidos. Si el reintento deja algo para que decida el operador (`pending_draft`), devuelve
        ese borrador sin validar: la validación sigue cuando el operador responde.

        Raises:
            CrosswalkConfigInvalidError: si la última validación todavía pide un reintento
                (faltan columnas críticas). Antes de H4 ese resultado se ignoraba.
        """
        # 8. Guardado en disco
        output_path = context["output_config_path"]
        config_path = await asyncio.to_thread(self.save_config_file, draft["mappings"], draft["settings"], output_path)

        # 9. Validación funcional post-guardado (Hook). `attempts` sobrevive a la pausa del HITL: un
        # borrador que ya usó su reintento no vuelve a llamar al LLM
        val_result = await self.post_validate(config_path, context)
        attempts = draft.get("attempts", 0) + 1
        if _needs_retry(val_result) and draft["remaining_cols"] and attempts < _MAX_VALIDATIONS:
            logger.info(f"[{self.__class__.__name__}] Reintentando mapeo con feedback de validación...")
            draft = {**await self.retry_draft(draft, val_result, context), "attempts": attempts}
            if pending := self.pending_draft(draft, context):
                return pending
            config_path = await asyncio.to_thread(self.save_config_file, draft["mappings"], draft["settings"], output_path)
            val_result = await self.post_validate(config_path, context)
            attempts += 1

        if _needs_retry(val_result):
            raise CrosswalkConfigInvalidError(config_path, list(val_result.get("missing", [])), attempts)

        # 10. Construcción del resultado final
        return self.build_result(config_path, context)

    async def retry_draft(
        self, draft: dict[str, Any], val_result: dict[str, Any], context: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Rehace el borrador después de una validación fallida.

        Congela los mapeos que no tienen que ver con las columnas que faltan: el LLM solo propone
        los que faltan y no puede romper lo que ya funcionaba. La excepción es una columna origen
        mapeada a otro campo: si el LLM la propone para uno que falta, gana el campo que falta.
        """
        missing = set(val_result.get("missing", []))
        frozen = self.frozen_mappings([m for m in draft["mappings"] if m.get("replace") not in missing])
        feedback = val_result["retry_feedback"] + describe_previous_attempt(
            frozen, draft.get("discarded", []), context,
        )
        raw = await self.execute_llm_mapping(context, draft["remaining_cols"], feedback=feedback)
        covered = {m["replace"] for m in frozen}
        # `frozen_mappings` también descarta acá el 1:1 de reemplazo, que no corrige nada
        proposal = [
            m for m in self.frozen_mappings(self._validate_proposal(raw, context)) if m["replace"] not in covered
        ]
        reassigned = {m["left"] for m in proposal if m["replace"] in missing}
        retried = _merge_frozen([m for m in frozen if m["left"] not in reassigned], proposal)
        mappings = self.merge_mappings(draft["det_mappings"], retried, context)
        return {**draft, "mappings": mappings or draft["mappings"]}

    def frozen_mappings(self, mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Hook: mapeos válidos que se conservan en el reintento (por defecto, todos)."""
        return mappings

    def pending_draft(self, draft: dict[str, Any], context: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Hook: update del estado si el borrador necesita una decisión del operador; None si no."""
        return None

    # -----------------------------------------------------------------------
    # Pasos comunes implementados en la clase base
    # -----------------------------------------------------------------------

    def save_config_file(
        self,
        mappings: list[dict[str, Any]],
        settings: dict[str, Any],
        output_path: str,
    ) -> str:
        """Serializa la configuración a formato [mappings, settings]."""
        return save_crosswalk_config_json(mappings, settings, output_path)

    def merge_mappings(
        self,
        deterministic_mappings: list[dict[str, Any]],
        llm_mappings: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        Fusiona mapeos deterministas y del LLM dando precedencia a los deterministas.
        Evita duplicación por columna 'left'.
        """
        merged: list[dict[str, Any]] = []
        seen_lefts: set[str] = set()

        for m in deterministic_mappings:
            left = m.get("left", "")
            if left and left not in seen_lefts:
                merged.append(m)
                seen_lefts.add(left)

        for m in llm_mappings:
            left = m.get("left", "")
            if left and left not in seen_lefts:
                merged.append(m)
                seen_lefts.add(left)

        return merged

    @traceable(name="execute_llm_mapping", run_type="chain")
    async def execute_llm_mapping(
        self,
        context: dict[str, Any],
        remaining_columns: list[str],
        feedback: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Bucle de ejecución ReAct estándar para mapeo asistido por LLM.

        Los fallos del LLM se propagan y son fatales (D15): antes se tragaban y el flujo seguía
        con un mapeo vacío o 1:1 sin avisar.

        Raises:
            openai.OpenAIError: si fallan todos los proveedores de LLM.
            OutputParserException: si la propuesta de mapeos no respeta el esquema de la tool.
        """
        prompt = await asyncio.to_thread(self.build_prompt, context, remaining_columns, feedback=feedback)
        extra_tools = self.get_extra_tools(context)

        mappings_draft: list[dict[str, Any]] = []
        tool_called = False

        @tool
        def save_column_mappings(mappings: list[CrosswalkColumnMapping], thought: str = "") -> str:
            """
            Guarda la lista de mapeos de columnas propuestos.

            Args:
                mappings: Lista de objetos de mapeo con 'left' y 'replace'.
                thought: Razonamiento sobre la selección de metadatos o descarte.
            """
            nonlocal mappings_draft, tool_called
            tool_called = True
            logger.debug(f"[{self.__class__.__name__} - LLM thought]: {thought}")
            mappings_draft = [m.model_dump() for m in mappings]
            return f"OK: {len(mappings)} mapeos guardados."

        tools_list: list[BaseTool] = [save_column_mappings] + extra_tools

        llm = FallbackLLM(
            groq_model=config.CROSSWALK_MODEL,
            openrouter_model=config.CROSSWALK_MODEL,
        ).resolve()
        bound_llm = llm.bind_tools(tools_list)
        messages = [SystemMessage(content=prompt)]

        tool_map: dict[str, BaseTool] = {t.name: t for t in tools_list}

        for _ in range(self.max_llm_iterations):
            response = await bound_llm.ainvoke(messages)
            messages.append(response)
            if getattr(response, "invalid_tool_calls", None):
                raise OutputParserException(
                    f"El LLM llamó a una tool con argumentos que no son JSON válido: {response.invalid_tool_calls}"
                )
            if not response.tool_calls:
                break

            for tc in response.tool_calls:
                messages.append(ToolMessage(content=await _run_tool(tool_map, tc), tool_call_id=tc["id"]))
            if tool_called:
                break

        if not tool_called:
            logger.warning("[%s] El LLM terminó sin proponer mapeos.", self.__class__.__name__)
        return mappings_draft

    def validate_mappings(
        self,
        raw_mappings: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """
        Guardrail estático por defecto en memoria.
        Valida que 'left' exista en las columnas disponibles del CSV.
        """
        return validate_column_mappings_base(
            raw_mappings, context.get("columns", []), context.setdefault("discarded_mappings", []),
        )

    # -----------------------------------------------------------------------
    # Métodos abstractos y Hooks a especializar por las subclases
    # -----------------------------------------------------------------------

    @abstractmethod
    def prepare_context(self, state: dict[str, Any]) -> dict[str, Any]:
        """Extrae y estructura la información de entrada (archivos, columnas, paths)."""
        pass

    @abstractmethod
    def build_prompt(
        self,
        context: dict[str, Any],
        remaining_columns: list[str],
        feedback: Optional[str] = None,
    ) -> str:
        """Construye el prompt del sistema para el LLM."""
        pass

    @abstractmethod
    async def resolve_separator_settings(
        self,
        mappings: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Resuelve los separadores de campos multivalor y delimitadores de archivo."""
        pass

    @abstractmethod
    def build_result(self, config_path: str, context: dict[str, Any]) -> dict[str, Any]:
        """Construye el payload devuelto al estado de LangGraph."""
        pass

    # Hooks opcionales

    async def get_existing_config(self, state: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Hook: Comprueba si ya existe un config reutilizable."""
        return None

    def map_deterministic(
        self,
        context: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """
        Hook Nivel 1: Mapeo determinista previo al LLM.
        Devuelve (mapeos_resueltos, columnas_remanentes).
        """
        return [], context.get("columns", [])

    def get_extra_tools(self, context: dict[str, Any]) -> list[BaseTool]:
        """Hook: Devuelve herramientas adicionales para el LLM (ej. completar columnas por DOI)."""
        return []

    async def post_validate(self, config_path: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
        """
        Hook Nivel 4: Validación funcional post-guardado.
        Si devuelve dict con ok=False y retry_feedback, el template method reintenta el LLM.
        """
        return None


# Validaciones funcionales por config: la primera y la del reintento
_MAX_VALIDATIONS = 2


async def _run_tool(tool_map: dict[str, BaseTool], tool_call: dict[str, Any]) -> str:
    """
    Ejecuta la tool que pidió el LLM y devuelve su observación.

    Raises:
        OutputParserException: si los argumentos no respetan el esquema de la tool (D15).
    """
    if tool_call["name"] not in tool_map:
        return f"Tool desconocida: {tool_call['name']}"
    try:
        # `ainvoke` sirve para tools sync y async (las sync corren en un hilo)
        return str(await tool_map[tool_call["name"]].ainvoke(tool_call["args"]))
    except ValidationError as exc:
        raise OutputParserException(
            f"El LLM llamó a '{tool_call['name']}' con argumentos inválidos: {exc}"
        ) from exc


def describe_previous_attempt(
    valid: list[dict[str, Any]], discarded: Sequence[DiscardedMapping | str], context: dict[str, Any],
) -> str:
    """Feedback exacto de la propuesta anterior: qué se descartó y por qué, y qué se conserva."""
    sections: list[str] = []
    if discarded:
        sections.append(
            "Mapeos que propusiste y se DESCARTARON (corregilos o dejalos afuera):\n"
            + "\n".join(f"- {item}" for item in discarded)
        )
    if valid:
        sections.append(
            "Mapeos válidos que YA ESTÁN GUARDADOS (no los repitas; reusá una de sus columnas "
            "solo si es la única que sirve para un campo que falta):\n"
            + "\n".join(f"- left={m['left']!r} → replace={m['replace']!r}" for m in valid)
        )
    sections.append(f"Cabeceras del CSV, escritas exactamente así: {context.get('columns', [])}")
    sections.append(
        "Llamá a `save_column_mappings` SOLO con los mapeos nuevos o corregidos, y escribí tu análisis en `thought`."
    )
    return "\n\n" + "\n\n".join(sections)


def _without_mapped(columns: list[str], mappings: list[dict[str, Any]]) -> list[str]:
    """Columnas que ningún mapeo usa."""
    used = {column for m in mappings for column in columns_of_left(m["left"], columns)}
    return [column for column in columns if column not in used]


def _merge_frozen(frozen: list[dict[str, Any]], retried: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mapeos congelados más los del reintento que no usan una columna origen ya mapeada."""
    used = {m["left"] for m in frozen}
    return [*frozen, *(m for m in retried if m["left"] not in used)]


def _needs_retry(val_result: Optional[dict[str, Any]]) -> bool:
    """True si la validación funcional falló por columnas críticas (pide reintento con feedback)."""
    return bool(val_result) and not val_result.get("ok", True) and bool(val_result.get("retry_feedback"))
