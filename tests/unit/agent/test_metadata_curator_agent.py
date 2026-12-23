"""
Tests unitarios de helpers, respuesta final y tools del MetadataCuratorAgent.

Verifica de forma aislada, rápida y sin dependencias externas:
  1. Serialización del prompt en formato Markdown con bloque JSON estructurado.
  2. Inclusión y exclusión adecuada de campos vacíos y metadatos de curación.
  3. Respuesta final estructurada y su conversión a correcciones.
  4. Los estados que devuelve la tool `validate_with_enrichers`.
"""

from __future__ import annotations

import json
import re
from unittest.mock import patch

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from packages.bulk_import.agent.metadata_curator_agent import (
    CuratedRecord,
    CurationAnswer,
    _parse_answer,
    build_metadata_curator_agent,
    construir_mensaje_curacion,
    validate_with_enrichers,
)
from packages.bulk_import.clients.enrichers.base_enricher import EnricherServiceError


@pytest.mark.unit
class TestHelpersMensajeCuracion:
    """
    Tests unitarios de construir_mensaje_curacion().
    No requieren red, MinIO ni LLM.
    """

    FILA_CON_ANOMALIAS: dict = {
        "id": "39-jaiio-ast-06.pdf-PDFA.pdf",
        "title": "E s t i m * a A c g u i s á t n",
        "author": "Juan Pablo|Miguel María Elena",
        "description": "",
        "date": "",
        "type": "objeto de conferencia",
        "_curation": {
            "anomalias": {
                "title": ["CHARS_DISPERSOS"],
                "date": ["CAMPO_VACIO"],
                "description": ["CAMPO_VACIO"],
            },
            "score": 0.9,
        },
        "_corrections_applied": ["title:CHARS_DISPERSOS"],
    }

    def test_construir_mensaje_serializa_json_valido(self):
        """construir_mensaje_curacion() debe generar un HumanMessage con JSON válido."""
        msg = construir_mensaje_curacion([self.FILA_CON_ANOMALIAS])

        assert msg.content
        assert "```json" in msg.content

        # Extraer y parsear el JSON del bloque markdown
        match = re.search(r"```json\s*(\[.*?\])\s*```", msg.content, re.DOTALL)
        assert match, "No se encontró el bloque ```json``` en el mensaje"

        filas = json.loads(match.group(1))
        assert isinstance(filas, list)
        assert len(filas) == 1

    def test_construir_mensaje_incluye_campos_curation(self):
        """El mensaje debe incluir _curation y _corrections_applied."""
        msg = construir_mensaje_curacion([self.FILA_CON_ANOMALIAS])

        match = re.search(r"```json\s*(\[.*?\])\s*```", msg.content, re.DOTALL)
        filas = json.loads(match.group(1))
        fila = filas[0]

        assert "_curation" in fila, "Debe incluir _curation"
        assert "_corrections_applied" in fila, "Debe incluir _corrections_applied"
        assert fila["_curation"]["anomalias"]["title"] == ["CHARS_DISPERSOS"]

    def test_construir_mensaje_excluye_campos_vacios(self):
        """Los campos con valor vacío no deben aparecer (excepto id, _curation)."""
        msg = construir_mensaje_curacion([self.FILA_CON_ANOMALIAS])

        match = re.search(r"```json\s*(\[.*?\])\s*```", msg.content, re.DOTALL)
        filas = json.loads(match.group(1))
        fila = filas[0]

        # isbn y doi están vacíos y no deben aparecer
        assert "isbn" not in fila
        assert "doi" not in fila
        assert "id" in fila  # id siempre debe aparecer

    def test_construir_mensaje_multiples_filas(self):
        """Debe manejar múltiples filas correctamente."""
        fila2 = dict(self.FILA_CON_ANOMALIAS)
        fila2["id"] = "39-jaiio-ast-10.pdf-PDFA.pdf"
        msg = construir_mensaje_curacion([self.FILA_CON_ANOMALIAS, fila2])

        assert "2 filas" in msg.content


class _FakeModel:
    """Modelo curador doble: una respuesta de texto del ReAct y la estructurada (`answer`, o `text` sin tool call)."""

    def __init__(self, answer, text=""):
        self.answer = {"raw": AIMessage(content=text), "parsed": answer, "parsing_error": None}
        self.structured_messages = None

    def bind_tools(self, tools):
        return RunnableLambda(lambda _: AIMessage(content="Corregí el título."))

    def with_structured_output(self, schema, **_):
        def respond(messages):
            self.structured_messages = messages
            return self.answer
        return RunnableLambda(respond)


class TestStructuredAnswer:
    """La respuesta final sale de `with_structured_output` (D21 de H6)."""

    def test_to_correction_keeps_only_changes_and_flags(self):
        record = CuratedRecord(id="a.pdf", title="Nuevo", fields_to_review=["author"], correction_notes="n")
        assert record.to_correction() == {
            "id": "a.pdf", "title": "Nuevo", "correction_notes": "n", "author_curation_needed": True,
        }

    def test_blank_fields_are_not_corrections(self):
        """Aplicarlos borraría el dato original."""
        record = CuratedRecord(id="a", title="", author="  ", date="2020", correction_notes="n")
        assert record.to_correction() == {"id": "a", "date": "2020", "correction_notes": "n"}

    def test_unknown_field_is_rejected(self):
        with pytest.raises(ValidationError):
            CuratedRecord(id="a", fields_to_review=["titulo"], correction_notes="n")

    @pytest.mark.asyncio
    async def test_agent_returns_the_corrections(self):
        model = _FakeModel(CurationAnswer(records=[CuratedRecord(id="a.pdf", title="Nuevo", correction_notes="n")]))
        with patch("packages.bulk_import.agent.metadata_curator_agent._construir_modelo_curador", return_value=model):
            agent = await build_metadata_curator_agent()
        result = await agent.ainvoke({"messages": [construir_mensaje_curacion([{"id": "a.pdf"}])]})

        assert result["corrections"] == [{"id": "a.pdf", "title": "Nuevo", "correction_notes": "n"}]
        # El pedido final incluye lo que el agente decidió en el bucle ReAct
        assert "Corregí el título." in [m.content for m in model.structured_messages]

    @pytest.mark.asyncio
    async def test_missing_structured_answer_is_a_format_error(self):
        with patch("packages.bulk_import.agent.metadata_curator_agent._construir_modelo_curador", return_value=_FakeModel(None)):
            agent = await build_metadata_curator_agent()
        with pytest.raises(OutputParserException):
            await agent.ainvoke({"messages": [construir_mensaje_curacion([{"id": "a.pdf"}])]})

    @pytest.mark.parametrize("text", [
        '{"records": [{"id": "a", "correction_notes": "n"}]}',
        '[{"id": "a", "correction_notes": "n"}]',
        '```json\n{"id": "a", "correction_notes": "n"}\n```',
    ])
    def test_json_written_as_text_is_accepted(self, text):
        """Algunos proveedores ignoran `tool_choice` y escriben la respuesta como texto."""
        answer = _parse_answer(_FakeModel(None, text).answer)
        assert [record.id for record in answer.records] == ["a"]

    @pytest.mark.parametrize("text", [
        "No pude corregir nada.",
        '{"id": "a"}',
        '{"records": [{"id": "a", "correction_notes": "n"}, {"id": "b", "correc',
    ])
    def test_text_without_a_complete_answer_is_a_format_error(self, text):
        with pytest.raises(OutputParserException):
            _parse_answer(_FakeModel(None, text).answer)

    def test_invalid_tool_call_keeps_its_own_error(self):
        error = OutputParserException("argumentos inválidos")
        with pytest.raises(OutputParserException, match="argumentos inválidos"):
            _parse_answer({"raw": AIMessage(content=""), "parsed": None, "parsing_error": error})


class TestValidateWithEnrichers:
    """La tool distingue "no encontrado" de "no se pudo consultar" (D21 de H6)."""

    @staticmethod
    async def _validate(monkeypatch, answers: dict, **args) -> dict:
        async def enrich(provider, method, value):
            answer = answers[provider]
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr("packages.bulk_import.agent.metadata_curator_agent._enrich_with", enrich)
        return await validate_with_enrichers.ainvoke(args)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("crossref", "doi_negotiation", "status"), [
        ({"title": "T"}, {}, "found"),
        ({}, {"title": "T"}, "found"),
        (EnricherServiceError("Crossref", "503"), {"title": "T"}, "found"),
        ({}, {}, "not_found"),
        (EnricherServiceError("Crossref", "503"), {}, "service_error"),
        ({}, EnricherServiceError("DOINegotiation", "timeout"), "service_error"),
    ])
    async def test_doi_status(self, monkeypatch, crossref, doi_negotiation, status):
        result = await self._validate(
            monkeypatch, {"crossref": crossref, "doi_negotiation": doi_negotiation}, strategy="by_doi", doi="10.1/x",
        )
        assert (result["status"], result["found"]) == (status, status == "found")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [{"strategy": "by_isbn"}, {"strategy": "by_doi"}])
    async def test_invalid_request(self, monkeypatch, args):
        assert (await self._validate(monkeypatch, {}, **args))["status"] == "invalid_request"
