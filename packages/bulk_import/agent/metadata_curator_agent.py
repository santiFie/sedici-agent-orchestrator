"""
Agente de Curación de Metadatos PDF.

Agente LangGraph de la Capa 2 del pipeline de curación. Recibe filas
de metadatos pre-clasificadas como sospechosas por la Capa 1 (detectores
heurísticos) y aplica correcciones usando tools especializadas.

Herramientas disponibles:
    - re_extract_with_ocr:      Re-extrae el PDF con OCR (Tesseract + PyMuPDF).
    - validate_with_enrichers:  Consulta los catálogos bibliográficos, a través de AIRA.

Diseño deliberadamente conservador: el agente solo interviene en campos
con anomalías claras; si no puede corregir con certeza, marca el campo
como `curation_needed` en lugar de inventar valores.

Flujo del agente:
    START → metadata_curator → tools (si necesario) → metadata_curator → structure_answer → END

`structure_answer` pide la respuesta final con `with_structured_output` (D21 de H6): es una llamada
aparte porque los proveedores no aceptan tools y formato de salida en el mismo pedido.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated, Any, Literal, NotRequired, Optional, TypedDict

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain_core.utils.json import parse_json_markdown
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel, Field

from packages.bulk_import.clients.aira import aira_client
from packages.bulk_import.nodes.enrichment_rules import candidate_columns, generic_columns
from packages.bulk_import.utils.config import config
from packages.bulk_import.utils.get_local_model import FallbackLLM
from packages.bulk_import.utils.llm_content import message_text
from packages.bulk_import.utils.prompt_loader import load_agent_prompt
from packages.clients.aira import AiraEnricher, ConfirmedMetadata, MatchSuggestion, WorkRecord
from packages.clients.errors import ServiceError


logger = logging.getLogger(__name__)

def _construir_modelo_curador() -> FallbackLLM:
    """
    Instancia el modelo LLM para el agente curador con fallback automático.
    """
    return FallbackLLM(
        groq_model=config.METADATA_CURATOR_MODEL,
        nvidia_model="nvidia/nemotron-3.5-lightning-30b-a3b",  # gpt-oss-20b fue dado de baja en NVIDIA (410)
        openrouter_model=config.METADATA_CURATOR_MODEL,
    ).resolve()



# ---------------------------------------------------------------------------
# Estado del agente curador
# ---------------------------------------------------------------------------

class MetadataCuratorState(TypedDict):
    """Estado del agente curador de metadatos PDF."""
    messages: Annotated[list[BaseMessage], add_messages]
    corrections: NotRequired[list[dict[str, Any]]]  # respuesta final, una corrección por registro


# ---------------------------------------------------------------------------
# Formato de la respuesta final
# ---------------------------------------------------------------------------

MetadataField = Literal[
    "title", "author", "description", "date", "type", "subject",
    "issn", "isbn", "doi", "citation", "rights", "rightsurl",
]


class CuratedRecord(BaseModel):
    """Resultado de la curación de un registro."""

    id: str = Field(description="Identificador original del registro, sin cambios.")
    title: Optional[str] = Field(default=None, description="Título corregido. Solo si lo corregiste.")
    author: Optional[str] = Field(default=None, description="Autores corregidos. Solo si los corregiste.")
    description: Optional[str] = Field(default=None, description="Resumen corregido. Solo si lo corregiste.")
    date: Optional[str] = Field(default=None, description="Fecha corregida. Solo si la corregiste.")
    type: Optional[str] = Field(default=None, description="Tipo corregido. Solo si lo corregiste.")
    subject: Optional[str] = Field(default=None, description="Materias corregidas. Solo si las corregiste.")
    issn: Optional[str] = Field(default=None, description="ISSN corregido. Solo si lo corregiste.")
    isbn: Optional[str] = Field(default=None, description="ISBN corregido. Solo si lo corregiste.")
    doi: Optional[str] = Field(default=None, description="DOI corregido. Solo si lo corregiste.")
    citation: Optional[str] = Field(default=None, description="Cita corregida. Solo si la corregiste.")
    rights: Optional[str] = Field(default=None, description="Derechos corregidos. Solo si los corregiste.")
    rightsurl: Optional[str] = Field(default=None, description="URL de la licencia corregida. Solo si la corregiste.")
    fields_to_review: list[MetadataField] = Field(
        default_factory=list,
        description="Campos anómalos que no se pudieron recuperar con certeza y debe revisar una persona.",
    )
    correction_notes: str = Field(description="Qué herramienta se usó y por qué se tomó la decisión.")

    def to_correction(self) -> dict[str, Any]:
        """
        Campos corregidos, más `<campo>_curation_needed: True` por cada campo a revisar.

        Un texto vacío no es una corrección: algunos modelos completan así los campos que no cambiaron,
        y aplicarlo borraría el dato original.
        """
        correction = {
            name: value for name, value in self.model_dump(exclude={"fields_to_review"}).items()
            if value is not None and value.strip()
        }
        return {**correction, **{f"{name}_curation_needed": True for name in self.fields_to_review}}


class CurationAnswer(BaseModel):
    """Respuesta final del curador: un elemento por cada registro recibido."""

    records: list[CuratedRecord]


def _parse_answer(output: dict[str, Any]) -> CurationAnswer:
    """
    Respuesta estructurada del modelo (salida de `with_structured_output(include_raw=True)`).

    Algunos proveedores ignoran `tool_choice` y escriben el JSON como texto, a veces sin el objeto
    `records`: la lista de registros sola, o un único registro. El contenido es válido igual.

    Raises:
        OutputParserException: si no hay una respuesta con el formato pedido.
    """
    if output["parsing_error"]:
        raise output["parsing_error"]
    if output["parsed"] is not None:
        return output["parsed"]
    try:
        # `json.loads` y no el parser por defecto, que completa un JSON cortado a la mitad
        data = parse_json_markdown(message_text(output["raw"].content), parser=json.loads)
        if isinstance(data, dict) and "records" not in data:
            data = [data]
        return CurationAnswer.model_validate({"records": data} if isinstance(data, list) else data)
    except ValueError as exc:  # incluye JSONDecodeError, ValidationError y OutputParserException
        raise OutputParserException("El curador no devolvió el resultado con el formato pedido.") from exc


_FINAL_ANSWER_REQUEST = (
    "Devolvé ahora el resultado final de la curación con el formato pedido, un elemento por registro. "
    "Usá solo lo que ya decidiste y lo que devolvieron las herramientas."
)


# ---------------------------------------------------------------------------
# Definición de tools del agente curador
# ---------------------------------------------------------------------------

@tool
def re_extract_with_ocr(pdf_path: str) -> dict[str, Any]:
    """
    Re-extrae metadatos de un PDF habilitando OCR para manejo de imágenes
    y texto no seleccionable.

    Estrategia de dos pasos:
      1. PyMuPDF con extracción por bloques (mantiene estructura de layout).
      2. Si falla o el resultado es pobre, aplica Tesseract OCR por página.

    Usar cuando:
      - El título o campos clave tienen CHARS_DISPERSOS (texto en columnas OCR).
      - El abstract tiene TEXTO_PEGADO grave irrecuperable con heurísticas.
      - El texto presenta RUIDO_CARACTERES o artefactos de extracción en un archivo PDF.

    Args:
        pdf_path: Ruta absoluta o nombre del archivo PDF (ej. "39-jaiio-ast-06.pdf-PDFA.pdf").

    Returns:
        Dict con los metadatos re-extraídos. Incluye `"ocr_applied": true` si se usó Tesseract.
        Devuelve `{"error": "..."}` si el PDF no está disponible.
    """
    import os
    import io

    # Intentar con PyMuPDF primero (extracción estructurada por bloques)
    try:
        import fitz  # PyMuPDF

        # Verificar rutas posibles del PDF
        rutas_candidatas = [
            pdf_path,
            os.path.join("/tmp", pdf_path),
        ]

        doc = None
        ruta_usada = None
        for ruta in rutas_candidatas:
            if os.path.isfile(ruta):
                doc = fitz.open(ruta)
                ruta_usada = ruta
                break

        if doc is None:
            return {
                "error": f"PDF no encontrado en rutas: {rutas_candidatas}",
                "ocr_applied": False,
            }

        # Extraer texto de las primeras 3 páginas (suficiente para metadatos)
        textos: list[str] = []
        for i, page in enumerate(doc):
            if i >= 3:
                break
            texto_pagina = page.get_text("text")  # type: ignore
            if texto_pagina.strip():
                textos.append(texto_pagina)

        doc.close()
        texto_completo = "\n".join(textos)

        if texto_completo.strip():
            logger.info("[MetadataCuratorAgent] PyMuPDF extrajo %d chars de '%s'", len(texto_completo), pdf_path)
            return {
                "texto_extraido": texto_completo[:3000],  # Limitar para no saturar contexto
                "ocr_applied": False,
                "metodo": "pymupdf_blocks",
            }

    except ImportError:
        logger.warning("[MetadataCuratorAgent] PyMuPDF no disponible, intentando Tesseract")
    except Exception as exc:
        logger.warning("[MetadataCuratorAgent] PyMuPDF falló: %s. Intentando Tesseract.", exc)

    # Fallback: Tesseract OCR
    try:
        import pytesseract
        from PIL import Image
        import fitz  # PyMuPDF necesario también para renderizar páginas

        rutas_candidatas = [pdf_path, os.path.join("/tmp", pdf_path)]
        ruta_usada = next((r for r in rutas_candidatas if os.path.isfile(r)), None)

        if not ruta_usada:
            return {
                "error": f"PDF no disponible para OCR: {pdf_path}",
                "ocr_applied": False,
            }

        doc = fitz.open(ruta_usada)
        textos_ocr: list[str] = []

        for i, page in enumerate(doc):
            if i >= 2:  # Solo primeras 2 páginas para OCR (más costoso)
                break
            # Renderizar página como imagen a 200 DPI
            pix = page.get_pixmap(dpi=200)  # type: ignore
            img_bytes = pix.tobytes("png")
            img = Image.open(io.BytesIO(img_bytes))
            texto = pytesseract.image_to_string(img, lang="spa+eng")
            if texto.strip():
                textos_ocr.append(texto)

        doc.close()
        texto_ocr = "\n".join(textos_ocr)

        logger.info(
            "[MetadataCuratorAgent] Tesseract OCR extrajo %d chars de '%s'",
            len(texto_ocr), pdf_path,
        )
        return {
            "texto_extraido": texto_ocr[:3000],
            "ocr_applied": True,
            "metodo": "tesseract_ocr",
        }

    except ImportError:
        return {
            "error": "Tesseract (pytesseract) no instalado. Instalar con: pip install pytesseract",
            "ocr_applied": False,
        }
    except Exception as exc:
        logger.error("[MetadataCuratorAgent] Error en Tesseract OCR: %s", exc)
        return {"error": str(exc), "ocr_applied": False}


# Una sola obra: alcanza aunque varios catálogos no respondan (unos 30 s cada uno)
_LOOKUP_TIMEOUT = 90.0
_MAX_CANDIDATES = 2


@tool
async def validate_with_enrichers(
    strategy: str,
    doi: str = "",
    isbn: str = "",
    title: str = "",
) -> dict[str, Any]:
    """
    Consulta los catálogos bibliográficos (Crossref, OpenAlex, OpenLibrary) para un registro.

    Estrategias disponibles:
      - "by_doi":   datos oficiales de la obra. Usar si el DOI es legible.
      - "by_isbn":  datos oficiales del libro. Usar si no hay DOI. El ISBN de un capítulo o de una ponencia
                    es el del libro que lo contiene: comprobar que el título sea el del registro.
      - "by_title": obras con un título parecido, que pueden ser otras. NO sirve para corregir: es una pista
                    para la persona que revisa.

    NO llamar si el dato a consultar está corrupto.
    NO llamar más de una vez por registro.

    Args:
        strategy: Una de "by_doi", "by_isbn", "by_title".
        doi:      DOI del documento (requerido si strategy="by_doi").
        isbn:     ISBN del libro (requerido si strategy="by_isbn").
        title:    Título del documento (requerido si strategy="by_title").

    Returns:
        Dict con `status`:
          - "found":           `data` trae los metadatos oficiales de la obra con ese DOI o ISBN.
          - "unverified":      `candidates` trae obras parecidas, sin verificar. NO usar para corregir.
          - "not_found":       ningún catálogo tiene la obra.
          - "service_error":   no se pudieron consultar. NO significa que el identificador sea inválido.
          - "invalid_request": la estrategia no existe o falta su parámetro.
        Salvo en "found", `reason` explica el motivo.
    """
    strategy = strategy.lower().strip()
    value = {"by_doi": doi, "by_isbn": isbn, "by_title": title}.get(strategy, "").strip()
    if not value:
        return _no_answer(
            "invalid_request",
            f"Estrategia '{strategy}' no válida o parámetros vacíos. "
            "Usar: by_doi (con doi), by_isbn (con isbn), by_title (con title).",
        )
    try:
        async with aira_client(timeout=_LOOKUP_TIMEOUT) as client:
            result = await _look_up(AiraEnricher(client), strategy, value)
    except ServiceError as exc:
        # El agente puede seguir con el OCR: la falla no corta la curación
        logger.warning("[MetadataCuratorAgent] %s", exc)
        return _no_answer("service_error", str(exc))

    if result.status == "error":
        failed = ", ".join(result.sources_failed) or "falla interna del servicio"
        return _no_answer("service_error", f"No se pudieron consultar los catálogos: {failed}")
    if isinstance(result, ConfirmedMetadata) and result.metadata:
        return {"found": True, "status": "found", "strategy": strategy, "data": generic_columns(result.metadata)}
    if isinstance(result, MatchSuggestion) and result.candidates:
        return {
            **_no_answer("unverified", "Obras con un título parecido: pueden ser otras. No las uses para corregir."),
            "candidates": [candidate_columns(item) for item in result.candidates[:_MAX_CANDIDATES]],
        }
    return _no_answer("not_found", f"{strategy}: '{value[:60]}' no está en los catálogos")


def _no_answer(status: str, reason: str) -> dict[str, Any]:
    return {"found": False, "status": status, "reason": reason}


async def _look_up(enricher: AiraEnricher, strategy: str, value: str) -> ConfirmedMetadata | MatchSuggestion:
    """Consulta de una sola obra. Solo por DOI o ISBN la respuesta es confiable."""
    if strategy == "by_doi":
        return await enricher.enrich_by_doi(value)
    if strategy == "by_isbn":
        return await enricher.enrich_by_isbn(value)
    ((suggestion,),) = [batch async for batch in enricher.suggest([WorkRecord("1", title=value)])]
    return suggestion


# ---------------------------------------------------------------------------
# Construcción del agente curador
# ---------------------------------------------------------------------------

_CURATOR_TOOLS = [re_extract_with_ocr, validate_with_enrichers]


async def build_metadata_curator_agent():
    """
    Construye el grafo del agente curador de metadatos.

    Selecciona el modelo LLM con fallback automático (Groq → Nvidia → OpenRouter)
    usando `_construir_modelo_curador()`. Vincula las dos tools de curación:
    OCR y validación con enrichers.

    Returns:
        Grafo compilado listo para ser invocado con un HumanMessage. Su estado final
        trae las correcciones en `corrections`.

    Raises:
        LLMNotConfiguredError: si no hay ningún proveedor de LLM configurado.
    """
    model = _construir_modelo_curador()
    curator_model = model.bind_tools(tools=_CURATOR_TOOLS)
    # `function_calling` y no `json_schema`: es lo que ya soportan los tres proveedores para las tools
    answer_model = model.with_structured_output(CurationAnswer, method="function_calling", include_raw=True)

    async def metadata_curator_node(state: MetadataCuratorState) -> dict:
        """
        Nodo principal del agente curador.

        Recibe el estado con los mensajes del usuario (la lista de filas
        sospechosas en JSON), construye el prompt del sistema y llama al
        modelo con las herramientas disponibles.
        """
        sys_msg = SystemMessage(content=await asyncio.to_thread(load_agent_prompt, "metadata_curator_agent"))
        prompt = [sys_msg] + state["messages"]
        response = await curator_model.ainvoke(prompt)
        return {"messages": [response]}

    async def structure_answer_node(state: MetadataCuratorState) -> dict:
        """Pide la respuesta final con el formato de `CurationAnswer`, a partir de la conversación."""
        sys_msg = SystemMessage(content=await asyncio.to_thread(load_agent_prompt, "metadata_curator_agent"))
        output = await answer_model.ainvoke([sys_msg, *state["messages"], HumanMessage(content=_FINAL_ANSWER_REQUEST)])
        return {"corrections": [record.to_correction() for record in _parse_answer(output).records]}

    workflow = StateGraph(MetadataCuratorState)

    workflow.add_node("metadata_curator", metadata_curator_node)
    workflow.add_node("tools", ToolNode(tools=_CURATOR_TOOLS))

    workflow.add_edge(START, "metadata_curator")
    workflow.add_node("structure_answer", structure_answer_node)
    workflow.add_conditional_edges(
        "metadata_curator", tools_condition, {"tools": "tools", END: "structure_answer"},
    )
    workflow.add_edge("tools", "metadata_curator")
    workflow.add_edge("structure_answer", END)

    return workflow.compile(name="MetadataCuratorGraph")



# ---------------------------------------------------------------------------
# Helper: construir el mensaje de entrada al agente
# ---------------------------------------------------------------------------

def construir_mensaje_curacion(filas_sospechosas: list[dict]) -> HumanMessage:
    """
    Construye el HumanMessage de entrada al agente curador con las filas
    sospechosas serializadas en JSON compacto.

    Incluye solo los campos relevantes para minimizar el uso de la ventana
    de contexto: se excluyen campos con valor vacío y se mantienen los
    metadatos de curación (_curation) para que el agente sepa qué buscar.

    Args:
        filas_sospechosas: Lista de dicts con anomalías pre-clasificadas.

    Returns:
        HumanMessage con las filas en formato JSON compacto.
    """
    # Serializar compacto: excluir campos vacíos para ahorrar tokens
    filas_compactas = []
    for fila in filas_sospechosas:
        fila_compacta = {
            k: v for k, v in fila.items()
            if v not in (None, "", [], {}) or k in ("id", "_curation", "_corrections_applied")
        }
        filas_compactas.append(fila_compacta)

    contenido = (
        f"Curá las siguientes {len(filas_compactas)} filas de metadatos.\n"
        f"Cada fila incluye `_curation.anomalias` con las anomalías detectadas "
        f"y `_corrections_applied` con las correcciones ya aplicadas automáticamente.\n\n"
        f"```json\n{json.dumps(filas_compactas, ensure_ascii=False, indent=2)}\n```"
    )

    return HumanMessage(content=contenido)
