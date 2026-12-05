"""
Tests de `message_text`: el texto de una respuesta del LLM según el proveedor.

Los casos salen de llamadas reales a Groq, NVIDIA y OpenRouter a través de LiteLLM
(`FallbackChatLiteLLMRouter`).
"""

import pytest
from langchain_core.messages import AIMessage

from core.nodes.curation_nodes import CurationOrchestrator
from core.utils.llm_content import message_text

GROQ = "\\s*;\\s*"
NVIDIA_OR_OPENROUTER = [
    {"type": "thinking", "thinking": "We need to respond with only the regex..."},
    {"type": "text", "text": "\\s*;\\s*"},
]
TOOL_CALL_ONLY = [{"type": "thinking", "thinking": "We need to use the test_regex tool..."}]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (GROQ, "\\s*;\\s*"),                                  # Groq: str
        ("", ""),                                             # Groq con una llamada a tool: content vacío
        (NVIDIA_OR_OPENROUTER, "\\s*;\\s*"),                  # NVIDIA y OpenRouter: razonamiento + texto
        (TOOL_CALL_ONLY, ""),                                 # solo razonamiento: no hay texto
        ([{"type": "thinking", "thinking": "..."}], ""),      # sin tokens para contestar
        ([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "ab"),
        (["a", {"type": "text", "text": "b"}], "ab"),
        ([{"type": "reasoning", "text": "no es la respuesta"}, {"type": "output_text", "text": "ok"}], "ok"),
        ([{"type": "tool_use", "name": "t", "input": {}}], ""),
        ([{"text": "sin type"}], "sin type"),
        ([], ""),
        (None, ""),
    ],
)
def test_message_text(content, expected):
    assert message_text(content) == expected


def test_message_text_of_a_real_message():
    assert message_text(AIMessage(content=NVIDIA_OR_OPENROUTER).content).strip() == "\\s*;\\s*"


def test_curation_reads_the_final_answer_of_any_provider():
    """Con NVIDIA/OpenRouter la respuesta final del agente llega en bloques: antes se descartaba y devolvía ''. """
    answer = '[{"id": "a.pdf", "title": "Corregido"}]'
    groq = {"messages": [AIMessage(content=answer)]}
    other = {"messages": [AIMessage(content=[{"type": "thinking", "thinking": "..."}, {"type": "text", "text": answer}])]}

    assert CurationOrchestrator._extract_agent_response(groq) == answer
    assert CurationOrchestrator._extract_agent_response(other) == answer


class _FakeLLM:
    """LLM que responde siempre con el mismo `AIMessage` (sin llamadas a tools)."""

    def __init__(self, content):
        self._content = content

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return AIMessage(content=self._content)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [GROQ, NVIDIA_OR_OPENROUTER], ids=["groq", "nvidia_openrouter"])
async def test_regex_react_agent_accepts_any_provider_format(tmp_path, content):
    """Antes, con NVIDIA/OpenRouter `response.content.strip()` lanzaba AttributeError y rompía el nodo."""
    from core.nodes.source_to_generic.node import _phase2b_react_regex

    csv_path = tmp_path / "source.csv"
    csv_path.write_text("authors\nPerez, J; Gomez, A\nDiaz, L; Ruiz, M\n", encoding="utf-8")
    head_rows = [{"authors": "Perez, J; Gomez, A"}, {"authors": "Diaz, L; Ruiz, M"}]

    regex = await _phase2b_react_regex(_FakeLLM(content), str(csv_path), "authors", head_rows)

    assert regex == "\\s*;\\s*"


@pytest.mark.asyncio
async def test_detect_separator_reads_the_answer_of_a_block_response():
    """`detect_separator` tragaba el AttributeError y devolvía 'unknown' aunque el LLM hubiera elegido bien."""
    from core.nodes.source_to_generic.helpers import detect_separator

    answer = [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "<thought>ok</thought><answer>1</answer>"}]

    result = await detect_separator(["Perez, J; Gomez, A"], _FakeLLM(answer))

    assert result["type"] != "unknown"
