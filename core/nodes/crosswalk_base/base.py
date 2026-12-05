"""
Clase base abstracta con el patrón Template Method para generadores de crosswalk.

Los pasos que hacen I/O (LLM, servicio de crosswalk, Crossref) son async:
`generate_config`, `draft_config`, `finalize_config`, `execute_llm_mapping` y
los hooks `get_existing_config`, `resolve_separator_settings` y `post_validate`.
Los pasos locales siguen siendo síncronos, pero los que tocan archivos
(`prepare_context`, `map_deterministic`, `build_prompt`, `save_config_file`) se
llaman con `asyncio.to_thread` para no bloquear el event loop.
"""

import asyncio
from abc import ABC, abstractmethod
import logging
from typing import Any, Callable, Optional

from langchain_core.messages import SystemMessage, ToolMessage
from langchain_core.tools import tool, BaseTool
from langsmith import traceable

from core.utils.config import config
from core.utils.get_local_model import FallbackLLM
from core.nodes.crosswalk_base.models import CrosswalkColumnMapping
from core.nodes.crosswalk_base.helpers import (
    save_crosswalk_config_json,
    validate_column_mappings_base,
)

logger = logging.getLogger(__name__)


class CrosswalkConfigInvalidError(Exception):
    """
    El config generado sigue sin pasar la validación funcional (faltan columnas críticas)
    después de los reintentos con feedback. Los nodos lo reportan como `CROSSWALK_CONFIG_INVALID`.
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
        {"det_mappings", "mappings", "remaining_cols", "settings"}.
        """
        # 3. Mapeo determinista (Nivel 1)
        det_mappings, remaining_cols = await asyncio.to_thread(self.map_deterministic, context)

        # 4. Mapeo con LLM (Nivel 2) si hay columnas remanentes
        llm_mappings: list[dict[str, Any]] = []
        if remaining_cols:
            raw_llm_mappings = await self.execute_llm_mapping(context, remaining_cols)
            # 5. Guardrail estático en memoria (Nivel 3)
            llm_mappings = self.validate_mappings(raw_llm_mappings, context)

        # 6. Fusión de mapeos
        all_mappings = self.merge_mappings(det_mappings, llm_mappings, context)

        # 7. Resolución de separadores y delimitadores
        settings = await self.resolve_separator_settings(all_mappings, context)

        return {
            "det_mappings": det_mappings,
            "mappings": all_mappings,
            "remaining_cols": remaining_cols,
            "settings": settings,
        }

    async def finalize_config(self, draft: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        """
        Pasos 8 a 10: guardado, validación funcional (con reintento) y resultado.

        Raises:
            CrosswalkConfigInvalidError: si la última validación todavía pide un reintento
                (faltan columnas críticas). Antes de H4 ese resultado se ignoraba.
        """
        det_mappings = draft["det_mappings"]
        remaining_cols = draft["remaining_cols"]
        settings = draft["settings"]

        # 8. Guardado en disco
        output_path = context["output_config_path"]
        config_path = await asyncio.to_thread(self.save_config_file, draft["mappings"], settings, output_path)

        # 9. Validación funcional post-guardado (Hook)
        val_result = await self.post_validate(config_path, context)
        attempts = 1
        if _needs_retry(val_result) and remaining_cols:
            print(f"[{self.__class__.__name__}] Reintentando mapeo con feedback de validación...")
            retry_raw = await self.execute_llm_mapping(
                context, remaining_cols, feedback=val_result["retry_feedback"]
            )
            retry_mappings = self.validate_mappings(retry_raw, context)
            all_mappings = self.merge_mappings(det_mappings, retry_mappings, context)
            config_path = await asyncio.to_thread(self.save_config_file, all_mappings, settings, output_path)
            val_result = await self.post_validate(config_path, context)
            attempts = 2

        if _needs_retry(val_result):
            raise CrosswalkConfigInvalidError(config_path, list(val_result.get("missing", [])), attempts)

        # 10. Construcción del resultado final
        return self.build_result(config_path, context)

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
            print(f"[{self.__class__.__name__} - LLM thought]: {thought}")
            mappings_draft = [m.model_dump() for m in mappings]
            return f"OK: {len(mappings)} mapeos guardados."

        tools_list: list[BaseTool] = [save_column_mappings] + extra_tools

        try:
            llm = FallbackLLM(
                groq_model=config.CROSSWALK_MODEL,
                openrouter_model=config.CROSSWALK_MODEL,
            ).resolve()
            bound_llm = llm.bind_tools(tools_list)
            messages = [SystemMessage(content=prompt)]

            tool_map: dict[str, Callable] = {t.name: t for t in tools_list}

            for iteration in range(self.max_llm_iterations):
                response = await bound_llm.ainvoke(messages)
                messages.append(response)

                if response.tool_calls:
                    for tc in response.tool_calls:
                        name = tc["name"]
                        if name in tool_map:
                            # `ainvoke` sirve para tools sync y async (las sync corren en un hilo)
                            res = await tool_map[name].ainvoke(tc["args"])
                        else:
                            res = f"Tool desconocida: {name}"
                        messages.append(ToolMessage(content=str(res), tool_call_id=tc["id"]))

                    if tool_called:
                        break
                else:
                    break

        except Exception as exc:
            logger.warning("[%s] Excepción durante la invocación del LLM: %s", self.__class__.__name__, exc)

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
        return validate_column_mappings_base(raw_mappings, context.get("columns", []))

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
        """Hook: Devuelve herramientas adicionales para el LLM (ej. Crossref)."""
        return []

    async def post_validate(self, config_path: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
        """
        Hook Nivel 4: Validación funcional post-guardado.
        Si devuelve dict con ok=False y retry_feedback, el template method reintenta el LLM.
        """
        return None


def _needs_retry(val_result: Optional[dict[str, Any]]) -> bool:
    """True si la validación funcional falló por columnas críticas (pide reintento con feedback)."""
    return bool(val_result) and not val_result.get("ok", True) and bool(val_result.get("retry_feedback"))
