"""
Tests unitarios del generador de crosswalk de la fuente (D18 y D19 de H6): guardrail, reintento
que conserva lo válido, detección del separador y revisión desde la Fase 4. Sin servicios ni LLM reales.
"""

import csv
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command

import packages.bulk_import.nodes.source_to_generic.helpers as helpers
import packages.bulk_import.nodes.source_to_generic.node as node_module
import packages.bulk_import.subgraphs.crosswalk_dedup as subgraph_module
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.nodes.crosswalk_base.helpers import resolve_left, validate_column_mappings_base
from packages.bulk_import.nodes.source_to_generic.node import SourceToGenericCrosswalkGenerator, _phase2b_react_regex
from packages.bulk_import.state import State

AUTHORS = ["Pérez, Juan; Gómez, Ana", "López, Eva; Díaz, Leo"]


@pytest.fixture(autouse=True)
def custom_regexes(monkeypatch, tmp_path):
    """Base de regex aprobados temporal y vacía."""
    path = tmp_path / "custom_regexes.json"
    monkeypatch.setattr(helpers, "CUSTOM_REGEX_FILE", path)
    return path


# ---------------------------------------------------------------------------
# Guardrail
# ---------------------------------------------------------------------------

class TestGuardrail:

    def test_case_difference_is_rescued(self):
        assert resolve_left("AUTHORS+title", ["Authors", "Title"]) == ("Authors+Title", [])

    def test_ambiguous_case_is_not_guessed(self):
        assert resolve_left("AUTHORS", ["Authors", "authors"]) == (None, ["AUTHORS"])

    @pytest.mark.parametrize(("left", "expected"), [
        ("author*", ("author*", [])),
        ("AUTHOR*", ("author1+author2", [])),  # el motor distingue mayúsculas: se reemplaza por las columnas
        ("creator*", (None, ["creator*"])),
    ])
    def test_wildcard_must_match_a_column(self, left, expected):
        assert resolve_left(left, ["author1", "author2", "title"]) == expected

    def test_field_outside_the_schema_is_reported_as_discarded(self):
        context = {"columns": ["T", "X"], "head_rows": []}
        SourceToGenericCrosswalkGenerator().validate_mappings(
            [{"left": "T", "replace": "title"}, {"left": "X", "replace": "inventado"}], context,
        )
        assert ["inventado" in str(item) for item in context["discarded_mappings"]] == [True]

    def test_required_is_always_false(self):
        """`required=true` hace que crosswalk descarte la fila entera si la celda está vacía."""
        (mapping,) = validate_column_mappings_base([{"left": "T", "replace": "title", "required": True}], ["T"])
        assert mapping["required"] is False

    def test_discards_explain_why(self):
        discarded = []
        assert validate_column_mappings_base([{"left": "Autores", "replace": "author"}], ["Authors"], discarded) == []
        assert "'Autores'" in str(discarded[0]) and "no existe" in str(discarded[0])


# ---------------------------------------------------------------------------
# Muestra de validación
# ---------------------------------------------------------------------------

class TestValidationSample:

    def test_sample_keeps_the_source_delimiter(self, tmp_path):
        source = tmp_path / "s.csv"
        source.write_text("title;authors\nUno;Pérez, J\n", encoding="utf-8")
        with open(helpers._write_validation_sample(str(source), 3), encoding="utf-8") as fh:
            assert list(csv.DictReader(fh, delimiter=";")) == [{"title": "Uno", "authors": "Pérez, J"}]

    @pytest.mark.asyncio
    async def test_service_failure_is_not_a_bad_config(self, tmp_path, monkeypatch):
        """D18: antes el LLM recibía "faltan columnas" con el crosswalk caído."""
        source = tmp_path / "s.csv"
        source.write_text("title\nUno\n", encoding="utf-8")
        client = AsyncMock()
        client.__aenter__.return_value.run_crosswalk.side_effect = httpx.ConnectError("caído")
        client.__aexit__.return_value = False
        monkeypatch.setattr(helpers, "crosswalk_client", lambda: client)
        with pytest.raises(httpx.ConnectError):
            await helpers._create_validation_sample(str(source), "/cfg.json")


# ---------------------------------------------------------------------------
# Reintento de la Fase 4
# ---------------------------------------------------------------------------

def _mapping(left: str, replace: str) -> dict:
    return {"left": left, "replace": replace, "default": "", "required": False, "filter": "trim"}


class TestRetryDraft:

    @pytest.mark.asyncio
    async def test_retry_keeps_valid_mappings_and_explains_the_discards(self):
        generator = SourceToGenericCrosswalkGenerator()
        generator.execute_llm_mapping = AsyncMock(return_value=[
            {"left": "Date", "replace": "date"},
            {"left": "Other", "replace": "title"},  # intenta pisar un mapeo que ya funcionaba
        ])
        draft = {
            "det_mappings": [], "mappings": [_mapping("Title", "title")], "remaining_cols": ["Title", "Date", "Other"],
            "settings": {}, "discarded": ["left='Fecha' → replace='date': no existe"],
        }
        context = {"columns": ["Title", "Date", "Other"], "head_rows": []}

        retried = await generator.retry_draft(draft, {"retry_feedback": "Falta date", "missing": ["date"]}, context)

        assert {(m["left"], m["replace"]) for m in retried["mappings"]} == {("Title", "title"), ("Date", "date")}
        feedback = generator.execute_llm_mapping.call_args.kwargs["feedback"]
        assert "Falta date" in feedback and "left='Fecha'" in feedback and "left='Title'" in feedback


    @staticmethod
    async def _retry(proposal: list[dict]) -> set:
        generator = SourceToGenericCrosswalkGenerator()
        generator.execute_llm_mapping = AsyncMock(return_value=proposal)
        columns = ["Title", "Document Type", "Date"]
        draft = {
            "det_mappings": [], "mappings": [_mapping("Title", "title"), _mapping("Document Type", "subject")],
            "remaining_cols": columns, "settings": {}, "discarded": [],
        }
        generator.resolve_separator_settings = AsyncMock(return_value={})
        context = {"columns": columns, "head_rows": [dict.fromkeys(columns, "x")]}
        retried = await generator.retry_draft(draft, {"retry_feedback": "Falta type", "missing": ["type"]}, context)
        return {(m["left"], m["replace"]) for m in retried["mappings"]}

    @pytest.mark.asyncio
    async def test_missing_field_can_take_a_column_mapped_to_another(self):
        """Si no, la corrección correcta se descartaba y el config quedaba inválido."""
        assert await self._retry([{"left": "Document Type", "replace": "type"}]) == {
            ("Title", "title"), ("Document Type", "type"),
        }

    @pytest.mark.asyncio
    async def test_useless_retry_does_not_add_one_to_one_mappings(self):
        assert await self._retry([{"left": "No existe", "replace": "type"}]) == {
            ("Title", "title"), ("Document Type", "subject"),
        }


class TestLlmFailures:
    """D15: un fallo del LLM no se disfraza de "sin mapeos"."""

    @staticmethod
    def _generator(monkeypatch, respond) -> tuple:
        import packages.bulk_import.nodes.crosswalk_base.base as base
        llm = SimpleNamespace(bind_tools=lambda tools: RunnableLambda(respond))
        monkeypatch.setattr(base, "FallbackLLM", lambda **_: SimpleNamespace(resolve=lambda: llm))
        generator = SourceToGenericCrosswalkGenerator()
        monkeypatch.setattr(generator, "build_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(generator, "get_extra_tools", lambda context: [])
        return generator

    @pytest.mark.asyncio
    async def test_exhausted_fallback_propagates(self, monkeypatch):
        def respond(_):
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://llm"))
        with pytest.raises(openai.APIConnectionError):
            await self._generator(monkeypatch, respond).execute_llm_mapping({}, ["a"])

    @pytest.mark.asyncio
    async def test_malformed_arguments_are_a_format_error(self, monkeypatch):
        call = {"name": "save_column_mappings", "args": {"mappings": "no es una lista"}, "id": "1"}
        with pytest.raises(OutputParserException):
            await self._generator(
                monkeypatch, lambda _: AIMessage(content="", tool_calls=[call]),
            ).execute_llm_mapping({}, ["a"])


# ---------------------------------------------------------------------------
# Fase 2
# ---------------------------------------------------------------------------

def _answer(text: str):
    return SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content=text)))


class TestDetectSeparator:

    @pytest.mark.asyncio
    async def test_without_llm_takes_the_first_that_passes(self):
        assert await helpers.detect_separator(AUTHORS) == {"type": "literal", "value": ";"}

    @pytest.mark.asyncio
    async def test_wrong_choice_is_rejected_with_a_diagnosis(self):
        """La opción 2 es la coma: deja juntos a los autores. La Fase 2b recibe por qué falló."""
        result = await helpers.detect_separator(AUTHORS, _answer("<answer>2</answer>"))
        assert result["type"] == "unknown"
        assert "valores sin separar" in result["diagnosis"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["<answer>NINGUNA</answer>", "<answer>99</answer>", "no sé"])
    async def test_no_valid_choice_is_unknown(self, text):
        assert (await helpers.detect_separator(AUTHORS, _answer(text)))["type"] == "unknown"

    @pytest.mark.asyncio
    async def test_llm_failure_propagates(self):
        llm = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("sin LLM")))
        with pytest.raises(RuntimeError):
            await helpers.detect_separator(AUTHORS, llm)


class TestPhase2b:

    @pytest.mark.asyncio
    async def test_bad_pattern_returns_as_an_observation(self, tmp_path):
        path = tmp_path / "s.csv"
        path.write_text("a\n" + "\n".join(f'"{v}"' for v in AUTHORS) + "\n", encoding="utf-8")
        replies = iter([AIMessage(content="(["), AIMessage(content=r","), AIMessage(content=r"\s*;\s*")])
        seen = []

        def respond(messages):
            seen.append(messages[-1].content)
            return next(replies)

        llm = SimpleNamespace(bind_tools=lambda tools: RunnableLambda(respond))
        assert await _phase2b_react_regex(llm, str(path), "a", []) == r"\s*;\s*"
        assert "inválido" in seen[1] and "INCORRECTO" in seen[2]

    @pytest.mark.asyncio
    async def test_gives_up_without_a_default(self, tmp_path):
        path = tmp_path / "s.csv"
        path.write_text('a\n"Pérez, Juan; Gómez, Ana"\n', encoding="utf-8")
        llm = SimpleNamespace(bind_tools=lambda tools: RunnableLambda(lambda _: AIMessage(content="SIN_PATRON")))
        assert await _phase2b_react_regex(llm, str(path), "a", []) is None

    @staticmethod
    async def _propose(path, values, pattern) -> tuple:
        """Regex aceptado y lo que ve el agente después de proponer `pattern` sobre `values`."""
        path.write_text("a\n" + "".join(f'"{v}"\n' for v in values), encoding="utf-8")
        replies = iter([AIMessage(content=pattern), AIMessage(content="SIN_PATRON")])
        seen = []

        def respond(messages):
            seen.append(messages[-1].content)
            return next(replies)

        llm = SimpleNamespace(bind_tools=lambda tools: RunnableLambda(respond))
        return await _phase2b_react_regex(llm, str(path), "a", []), seen

    @pytest.mark.asyncio
    async def test_single_names_do_not_validate_a_pattern(self, tmp_path):
        """Que el patrón divida "Gomez, Juan Carlos" no prueba que haya dos autores."""
        regex, seen = await self._propose(tmp_path / "s.csv", ["Gomez, Juan Carlos", "Perez, Maria Elena"], r",\s*")
        assert regex is None
        assert "SIN EVIDENCIA" in seen[1] and "CORRECTO" not in seen[1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [r"**\s*;\s***", r"**`\s*;\s*`**", r"`\s*;\s*`"])
    async def test_markdown_around_the_final_pattern_is_removed(self, tmp_path, answer):
        regex, _ = await self._propose(tmp_path / "s.csv", AUTHORS, answer)
        assert regex == r"\s*;\s*"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("values", "expected"), [
        (AUTHORS, r"\s*;\s*"),
        (["Pérez Juan / Gómez Ana"], None),  # "SIN EVIDENCIA" no alcanza para usarlo sin que el agente lo proponga
    ])
    async def test_exhausted_agent_keeps_the_last_correct_pattern(self, tmp_path, values, expected):
        """El agente prueba un patrón correcto y después uno malo, pero nunca da la respuesta final."""
        path = tmp_path / "s.csv"
        path.write_text("a\n" + "".join(f'"{v}"\n' for v in values), encoding="utf-8")
        patterns = iter([r"\s*;\s*" if expected else r"\s/\s", "X", "X", "X", "X"])

        def respond(_):
            call = {"name": "test_regex_on_samples", "args": {"pattern": next(patterns)}, "id": "1"}
            return AIMessage(content="", tool_calls=[call])

        llm = SimpleNamespace(bind_tools=lambda tools: RunnableLambda(respond))
        assert await _phase2b_react_regex(llm, str(path), "a", []) == expected

    @pytest.mark.asyncio
    async def test_doubtful_cells_can_still_be_proposed(self, tmp_path):
        """Con dudas el regex se acepta como propuesta: lo confirma el operador."""
        regex, _ = await self._propose(tmp_path / "s.csv", ["Pérez Juan / Gómez Ana"], r"\s/\s")
        assert regex == r"\s/\s"


# ---------------------------------------------------------------------------
# SeparatorRegexReview en el subgrafo real
# ---------------------------------------------------------------------------

@pytest.fixture
def source_flow(monkeypatch, tmp_path):
    """CrosswalkDedupSubgraph real hasta MapSourceToGeneric; los LLM y la validación de la Fase 4 son dobles."""
    source = tmp_path / "source.csv"
    source.write_text("title,authors,creators\nUno,x,Pérez Juan ; Gómez Ana\nDos,y,López Eva ; Díaz Leo\n", encoding="utf-8")
    flow = SimpleNamespace(
        source=source,
        mapping=AsyncMock(return_value=[{"left": "title", "replace": "title"}, {"left": "creators", "replace": "author"}]),
        validate=AsyncMock(return_value={"ok": True}),
        react=AsyncMock(return_value=None),
        detect=AsyncMock(return_value={"type": "unknown", "value": ""}),
        mapped=[],
    )
    monkeypatch.setattr(node_module, "get_existing_config", AsyncMock(return_value=None))
    monkeypatch.setattr(node_module, "FallbackLLM", MagicMock())
    monkeypatch.setattr(node_module, "detect_separator", flow.detect)
    monkeypatch.setattr(node_module, "_phase2b_react_regex", flow.react)
    monkeypatch.setattr(SourceToGenericCrosswalkGenerator, "execute_llm_mapping", flow.mapping)
    monkeypatch.setattr(SourceToGenericCrosswalkGenerator, "post_validate", flow.validate)

    async def map_source(state):
        flow.mapped.append(state["source_crosswalk_config"])
        return {"node_errors": {"MapSourceToGeneric": build_error(
            "CROSSWALK_REQUEST_INVALID", "MapSourceToGeneric", "corte del test", input_path="a", config_path="b",
        )}, "termination": {"kind": "fatal", "code": "TEST"}}

    monkeypatch.setattr(subgraph_module, "map_source_to_generic", map_source)

    async def start():
        parent = StateGraph(State)
        parent.add_node("CrosswalkDedupSubgraph", await subgraph_module.build_crosswalk_dedup_subgraph())
        parent.add_edge(START, "CrosswalkDedupSubgraph")
        graph = parent.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "t"}}

        async def run(value):
            result = await graph.ainvoke(value, config)
            interrupts = result.get("__interrupt__")
            return interrupts[0].value if interrupts else result
        return run

    flow.start = start
    flow.state = {"source_csv_path": str(source), "source_name": "t", "workspace_dir": str(tmp_path), "node_errors": {}}
    return flow


def _settings(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)[1]


@pytest.mark.asyncio
async def test_operator_gives_a_literal_when_there_is_no_proposal(source_flow):
    """Sin propuesta del agente se pregunta igual: nunca se asume un separador por defecto."""
    run = await source_flow.start()
    payload = await run(source_flow.state)
    assert payload["kind"] == "validate_regex"
    assert [o["id"] for o in payload["options"]] == ["edit", "literal", "reject"]

    await run(Command(resume={"option_id": "literal", "values": {"separator": " ; "}}))

    assert _settings(source_flow.mapped[0])["original_separator"] == " ; "


@pytest.mark.asyncio
@pytest.mark.parametrize(("authors", "asks"), [
    (("Pérez Juan / Gómez Ana", "López Eva / Díaz Leo"), True),
    (("Pérez, Juan", "López, Eva"), False),
])
async def test_clear_subjects_do_not_hide_doubtful_authors(source_flow, authors, asks):
    """El separador sale de los temas, pero si puede haber autores juntos se le pregunta al operador."""
    source_flow.source.write_text(
        "title,creators,topics\n" + "".join(f'Uno,"{a}",Física; Química; Óptica\n' for a in authors), encoding="utf-8",
    )
    source_flow.mapping.return_value = [
        {"left": "title", "replace": "title"}, {"left": "creators", "replace": "author"},
        {"left": "topics", "replace": "subject"},
    ]
    source_flow.detect.return_value = {"type": "literal", "value": ";"}
    run = await source_flow.start()

    payload = await run(source_flow.state)

    if asks:
        assert payload["kind"] == "validate_regex"
        assert "un solo separador" in payload["evidence"][0]["text"]
        await run(Command(resume={"option_id": "literal", "values": {"separator": ";"}}))
    assert _settings(source_flow.mapped[0])["original_separator"] == ";"


@pytest.mark.asyncio
async def test_invalid_config_goes_to_review_and_can_be_regenerated(source_flow):
    """D18: el config inválido ya no es fatal; "retry" vuelve a GenerateSourceCrosswalkConfig."""
    source_flow.detect.return_value = {"type": "literal", "value": ";"}
    failed = {"ok": False, "retry_feedback": "Falta date", "missing": ["date"]}
    source_flow.validate.side_effect = [failed, failed, {"ok": True}]
    run = await source_flow.start()

    payload = await run(source_flow.state)
    assert payload["node"] == "ErrorReview[GenerateSourceCrosswalkConfig]"
    assert [o["id"] for o in payload["options"]] == ["retry", "abort"]

    await run(Command(resume={"option_id": "retry"}))
    assert len(source_flow.mapped) == 1


@pytest.mark.asyncio
async def test_retry_that_changes_the_author_column_asks_again(source_flow, custom_regexes):
    """
    H3 + D19: si el reintento de la Fase 4 cambia la columna de autores, Finalize no aplica el separador
    de la columna anterior: lo recalcula y vuelve a SeparatorRegexReview.
    """
    source_flow.source.write_text(
        "title,authors,creators\nUno,Pérez J ; Gómez A,Pérez Juan / Gómez Ana\nDos,Ruiz M ; Paz E,López Eva / Díaz Leo\n",
        encoding="utf-8",
    )
    source_flow.mapping.side_effect = [
        [{"left": "title", "replace": "title"}, {"left": "authors", "replace": "author"}],
        [{"left": "creators", "replace": "author"}],
    ]
    source_flow.react.side_effect = [r"\s*;\s*", r"\s*/\s*"]
    source_flow.validate.side_effect = [
        {"ok": False, "retry_feedback": "Falta author", "missing": ["author"]}, {"ok": True},
    ]
    run = await source_flow.start()

    first = await run(source_flow.state)
    assert first["evidence"][0]["code"] == r"\s*;\s*"
    second = await run(Command(resume={"option_id": "accept"}))
    assert second["evidence"][0]["code"] == r"\s*/\s*"
    assert not custom_regexes.exists()  # el primero nunca llegó a validarse: no se guarda

    await run(Command(resume={"option_id": "accept"}))

    assert _settings(source_flow.mapped[0])["separator_regex"] == r"\s*/\s*"
    assert [entry["pattern"] for entry in json.loads(custom_regexes.read_text(encoding="utf-8"))] == [r"\s*/\s*"]
