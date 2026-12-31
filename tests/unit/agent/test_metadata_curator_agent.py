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

import httpx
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
from tests.fixtures.fake_aira import FakeAira, candidate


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
    """
    La tool distingue "no encontrado" de "no se pudo consultar" (D21 de H6), y lo confirmado por DOI o ISBN
    de lo que solo se parece por título (spec 019, D10).
    """

    @pytest.fixture
    def aira(self, monkeypatch):
        fake = FakeAira()
        monkeypatch.setattr(
            "packages.bulk_import.agent.metadata_curator_agent.aira_client", lambda timeout: fake.client(),
        )
        return fake

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [{"strategy": "by_doi", "doi": " K "}, {"strategy": "BY_ISBN", "isbn": "K"}])
    async def test_found_by_identifier(self, aira, args):
        aira.works = {"K": {"title": "T", "authors": ["A", "B"], "year": 2010, "document_type": "book"}}
        result = await validate_with_enrichers.ainvoke(args)
        assert (result["status"], result["found"]) == ("found", True)
        expected = {"title": "T", "author": "A || B", "date": "2010", "type": "book"}
        assert {key: result["data"][key] for key in expected} == expected
        assert (aira.queries, aira.closed) == (["K"], True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args, answer", [
        ({"strategy": "by_doi", "doi": "K"}, "PARTIAL"), ({"strategy": "by_doi", "doi": "K"}, "NOT_FOUND"),
        ({"strategy": "by_isbn", "isbn": "K"}, "NOT_FOUND"), ({"strategy": "by_doi", "doi": "K"}, "ERROR"),
        ({"strategy": "by_title", "title": "K"}, "NOT_FOUND"), ({"strategy": "by_title", "title": "K"}, "ERROR"),
    ])
    async def test_other_answers(self, aira, args, answer):
        aira.works = {"K": {"status": answer, "title": "T"}}
        aira.resolved = {"K": {"status": answer, "sources_failed": ["openalex"] if answer == "ERROR" else []}}
        expected = {"PARTIAL": "found", "NOT_FOUND": "not_found", "ERROR": "service_error"}[answer]
        result = await validate_with_enrichers.ainvoke(args)
        assert (result["status"], result["found"]) == (expected, expected == "found")
        assert ("data" in result) == (expected == "found")
        if expected == "service_error":
            assert "openalex" in result["reason"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["MATCHED", "AMBIGUOUS"])
    async def test_title_is_never_a_confirmation(self, aira, status):
        """Ni siquiera `MATCHED`: el agente recibe candidatos para anotar, sin `data`."""
        first = candidate(title="K", authors=["A"], year=2010, doi="10.1/a", title_score=1.0)
        others = [candidate(title=f"K {i}", title_score=0.5) for i in range(3)]
        aira.resolved = {"K": {
            "status": status, "match": first if status == "MATCHED" else None, "candidates": [first, *others],
        }}
        result = await validate_with_enrichers.ainvoke({"strategy": "by_title", "title": "K"})
        assert (result["status"], result["found"], "data" in result) == ("unverified", False, False)
        assert len(result["candidates"]) == 2
        assert result["candidates"][0] == {
            "title": "K", "author": "A", "date": "2010", "doi": "10.1/a", "url": "https://doi.org/10.1/a",
        }
        assert aira.enrich_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [httpx.ConnectError("caída"), httpx.ReadTimeout("demora"), 500, 503, 422])
    @pytest.mark.parametrize("args", [{"strategy": "by_doi", "doi": "K"}, {"strategy": "by_title", "title": "K"}])
    async def test_a_failure_is_a_service_error(self, aira, failure, args):
        """El agente puede seguir con el PDF: la falla no corta la curación ni culpa al identificador."""
        aira.failures = [failure]
        result = await validate_with_enrichers.ainvoke(args)
        assert result["status"] == "service_error" and result["reason"]

    @pytest.mark.asyncio
    async def test_unexpected_errors_are_not_hidden(self, aira):
        aira.failures = [KeyError("bug")]
        with pytest.raises(KeyError):
            await validate_with_enrichers.ainvoke({"strategy": "by_doi", "doi": "K"})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [
        {"strategy": "by_issn", "title": "T"}, {"strategy": "by_doi"}, {"strategy": "by_isbn", "isbn": "  "},
    ])
    async def test_invalid_request(self, aira, args):
        """`by_issn` ya no existe: el ISSN identifica a la revista, no al artículo."""
        assert (await validate_with_enrichers.ainvoke(args))["status"] == "invalid_request"
        assert aira.clients == []

