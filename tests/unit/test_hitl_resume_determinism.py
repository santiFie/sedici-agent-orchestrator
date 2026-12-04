"""
Tests unitarios del hallazgo H3: HITL deterministas al reanudar.

Al reanudar un `interrupt()`, LangGraph re-ejecuta el nodo entero. Antes, el
LLM corría en el mismo nodo que el `interrupt()`: cada reanudación pedía otra
decisión, y el operador podía terminar aplicando una propuesta que no vio, o
su respuesta podía descartarse. Ahora el LLM corre en un nodo previo y su
resultado queda en el checkpoint.

Los tests compilan los nodos reales con un checkpointer en memoria y
comprueban que, al reanudar, el LLM no se vuelve a llamar y se aplica lo que
vio el operador. No requieren Docker ni LLM.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

import core.agent.dedup_recovery.agent as agent_module
import core.agent.dedup_recovery.handlers as handlers_module
import core.nodes.source_to_generic.helpers as source_helpers
import core.nodes.source_to_generic.node as source_module
from core.agent.dedup_recovery.agent import DEDUP_REVIEW_OPTIONS, dedup_recovery_node, dedup_recovery_presenter
from core.errors.review import ErrorReview
from core.agent.dedup_recovery.models import RecoveryDecision, StrategyResult
from core.nodes.source_to_generic.node import (
    SourceToGenericCrosswalkGenerator,
    finalize_source_crosswalk_config,
    generate_source_crosswalk_config,
    review_separator_regex,
)
from core.errors.report import build_error
from core.state import State
from core.subgraphs.crosswalk_dedup import route_post_recovery_attempt, route_post_source_crosswalk


def _interrupt(result: dict):
    """Payload del interrupt pendiente, o None si el grafo terminó."""
    interrupts = result.get("__interrupt__")
    return interrupts[0].value if interrupts else None


def _decision(**overrides) -> RecoveryDecision:
    fields = {
        "diagnosis": "Meses en inglés en la columna date",
        "confidence": "medium",  # no autorreparable: va al operador
        "is_ambiguous": False,
        "strategy": "value_mapping",
        "target_column": "date",
        "mapping_rules": {"June": "06"},
        "reasoning": "Mapeo simple",
    }
    return RecoveryDecision(**{**fields, **overrides})


# ---------------------------------------------------------------------------
# DedupRecoveryNode → ErrorReview[Deduplicate]
# ---------------------------------------------------------------------------

@pytest.fixture
def recovery_flow(monkeypatch):
    """
    DedupRecoveryNode y ErrorReview[Deduplicate] reales. El LLM devolvería otra
    decisión si se lo volviera a llamar; `executed` registra qué decisión se aplicó.
    """
    llm = AsyncMock(side_effect=[
        _decision(),
        _decision(diagnosis="Otra decisión", confidence="high", mapping_rules={"July": "07"}),
    ])
    executed: list[RecoveryDecision] = []

    def fake_execute(self, csv_path):
        executed.append(self)
        return StrategyResult(status="ok", modified_count=1)

    monkeypatch.setattr(agent_module, "retrieve_relevant_episodes", lambda **_: [])
    monkeypatch.setattr(agent_module, "invoke_recovery_agent", llm)
    monkeypatch.setattr(handlers_module, "persist_success_episode", MagicMock())
    monkeypatch.setattr(RecoveryDecision, "execute", fake_execute)

    review = ErrorReview("Deduplicate", options=DEDUP_REVIEW_OPTIONS, presenters={"dedup_recovery": dedup_recovery_presenter})
    builder = StateGraph(State)
    builder.add_node("DedupRecoveryNode", dedup_recovery_node)
    builder.add_node(review.node_name, review, destinations=review.destinations())
    builder.add_node("Deduplicate", lambda state: {})  # destino de RETRY; acá solo termina el flujo
    builder.add_edge(START, "DedupRecoveryNode")
    builder.add_conditional_edges("DedupRecoveryNode", route_post_recovery_attempt, {
        "Deduplicate": "Deduplicate",
        review.node_name: review.node_name,
    })
    builder.add_edge("Deduplicate", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "h3-dedup"}}

    async def run(value):
        return await graph.ainvoke(value, config)

    run.llm = llm
    run.executed = executed
    return run


_DEDUP_STATE = {
    "node_errors": {"Deduplicate": build_error(
        "DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado", detail="Valor de fecha inválido: 'June 2020'",
    )},
    "source_name": "scopus",
    "generic_source_csv_path": "/tmp/generic_source.csv",
}


@pytest.mark.asyncio
async def test_accepted_proposal_is_the_one_the_operator_saw(recovery_flow):
    """Al reanudar no se vuelve a llamar al LLM y se aplica la propuesta mostrada."""
    payload = _interrupt(await recovery_flow(_DEDUP_STATE))
    assert payload["kind"] == "error_review"
    assert [o["id"] for o in payload["options"]] == ["accept_proposal", "provide_manual_csv", "abort"]

    result = await recovery_flow(Command(resume={"option_id": "accept_proposal"}))

    assert recovery_flow.llm.call_count == 1
    assert [d.mapping_rules for d in recovery_flow.executed] == [{"June": "06"}]
    assert "Deduplicate" not in result["node_errors"]
    assert result["recovery_attempts"] == {"Deduplicate": 1}  # un intento del agente (D10)


@pytest.mark.asyncio
async def test_abort_is_never_discarded(recovery_flow):
    """Aunque una segunda decisión del LLM fuera autorreparable, el abort del operador se respeta."""
    await recovery_flow(_DEDUP_STATE)

    result = await recovery_flow(Command(resume={"option_id": "abort"}))

    assert recovery_flow.llm.call_count == 1
    assert recovery_flow.executed == []
    # Desde H4 el abort es una finalización human_abort, no un error abierto
    assert (result["termination"]["kind"], result["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert "Deduplicate" not in result["node_errors"]


@pytest.mark.asyncio
async def test_missing_manual_csv_asks_again(recovery_flow, tmp_path):
    """Un CSV manual inexistente vuelve a preguntar en lugar de lanzar FileNotFoundError (H8)."""
    await recovery_flow(_DEDUP_STATE)

    payload = _interrupt(await recovery_flow(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": str(tmp_path / "no_existe.csv")},
    })))

    assert payload["kind"] == "error_review"
    assert "no existe" in payload["feedback"]
    assert recovery_flow.llm.call_count == 1


@pytest.mark.asyncio
async def test_manual_review_strategy_offers_no_proposal(recovery_flow):
    """Sin estrategia de corrección, no se ofrece "aplicar la propuesta"."""
    recovery_flow.llm.side_effect = [_decision(strategy="manual_review", mapping_rules={})]

    payload = _interrupt(await recovery_flow(_DEDUP_STATE))

    assert [o["id"] for o in payload["options"]] == ["provide_manual_csv", "abort"]


@pytest.mark.asyncio
async def test_manual_csv_replaces_the_generic_csv_in_state(recovery_flow, tmp_path):
    """
    Con manual_review, el CSV corregido que indica el operador reemplaza al CSV
    genérico del estado: Deduplicate lo vuelve a leer desde esa misma ruta.
    """
    recovery_flow.llm.side_effect = [_decision(strategy="manual_review", mapping_rules={})]
    generic_csv = tmp_path / "generic_source.csv"
    generic_csv.write_text("id,date\n1,June 2020\n", encoding="utf-8")
    manual_csv = tmp_path / "corregido.csv"
    manual_csv.write_text("id,date\n1,2020-06\n", encoding="utf-8")

    await recovery_flow({**_DEDUP_STATE, "generic_source_csv_path": str(generic_csv)})
    result = await recovery_flow(Command(resume={"option_id": "provide_manual_csv", "values": {"csv_path": str(manual_csv)}}))

    assert result["generic_source_csv_path"] == str(generic_csv)
    assert generic_csv.read_text(encoding="utf-8") == "id,date\n1,2020-06\n"
    assert "Deduplicate" not in result["node_errors"]
    assert result["recovery_attempts"] == {"Deduplicate": 1}  # un intento del agente (D10)
    assert recovery_flow.executed == []
    assert recovery_flow.llm.call_count == 1


# ---------------------------------------------------------------------------
# GenerateSourceCrosswalkConfig → SeparatorRegexReview → FinalizeSourceCrosswalkConfig
# ---------------------------------------------------------------------------

PROPOSED_REGEX = r"\s*;\s*"


@pytest.fixture
def regex_flow(monkeypatch, tmp_path):
    """
    Nodos reales del crosswalk origen con los LLM sustituidos: el mapeo y la
    fase 2a devuelven un resultado fijo y el ReAct de la fase 2b propone un regex
    desconocido (y otro distinto si se lo volviera a llamar). La base de regex
    conocidos es un archivo temporal: `save_custom_regex` escribe de verdad.
    """
    csv_path = tmp_path / "source.csv"
    csv_path.write_text("title,authors\nUn título,Pérez Juan ; Gómez Ana\nOtro,López Eva ; Díaz Leo\n", encoding="utf-8")

    mapping = AsyncMock(return_value=[{"left": "title", "replace": "title"}, {"left": "authors", "replace": "author"}])
    react = AsyncMock(side_effect=[PROPOSED_REGEX, r"\s*/\s*"])
    monkeypatch.setattr(source_helpers, "CUSTOM_REGEX_FILE", tmp_path / "custom_regexes.json")
    save_regex = MagicMock(wraps=source_helpers.save_custom_regex)

    monkeypatch.setattr(source_module, "get_existing_config", AsyncMock(return_value=None))
    monkeypatch.setattr(source_module, "FallbackLLM", MagicMock())
    monkeypatch.setattr(source_module, "detect_separator", AsyncMock(return_value={"type": "unknown", "value": ""}))
    monkeypatch.setattr(source_module, "_phase2b_react_regex", react)
    monkeypatch.setattr(source_module, "is_known_regex", lambda _regex: False)
    monkeypatch.setattr(source_module, "save_custom_regex", save_regex)
    monkeypatch.setattr(SourceToGenericCrosswalkGenerator, "execute_llm_mapping", mapping)
    monkeypatch.setattr(SourceToGenericCrosswalkGenerator, "validate_mappings", lambda self, raw, ctx: raw)
    monkeypatch.setattr(SourceToGenericCrosswalkGenerator, "post_validate", AsyncMock(return_value={"ok": True}))

    builder = StateGraph(State)
    builder.add_node("GenerateSourceCrosswalkConfig", generate_source_crosswalk_config)
    builder.add_node("SeparatorRegexReview", review_separator_regex, destinations=review_separator_regex.destinations())
    builder.add_node("FinalizeSourceCrosswalkConfig", finalize_source_crosswalk_config)
    builder.add_edge(START, "GenerateSourceCrosswalkConfig")
    builder.add_conditional_edges("GenerateSourceCrosswalkConfig", route_post_source_crosswalk, {
        "SeparatorRegexReview": "SeparatorRegexReview",
        "MapSourceToGeneric": END,
    })
    builder.add_edge("FinalizeSourceCrosswalkConfig", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "h3-regex"}}

    async def run(value):
        return await graph.ainvoke(value, config)

    run.state = {"source_csv_path": str(csv_path), "source_name": "test_source"}
    run.mapping = mapping
    run.react = react
    run.save_regex = save_regex
    return run


def _saved_settings(result: dict) -> dict:
    with open(result["source_crosswalk_config"], encoding="utf-8") as fh:
        return json.load(fh)[1]


def _custom_patterns() -> list[str]:
    """Patrones guardados en la base de regex conocidos (vacía si el archivo no existe)."""
    if not source_helpers.CUSTOM_REGEX_FILE.exists():
        return []
    with open(source_helpers.CUSTOM_REGEX_FILE, encoding="utf-8") as fh:
        return [entry["pattern"] for entry in json.load(fh)]


@pytest.mark.asyncio
async def test_accepted_regex_is_the_one_the_operator_saw(regex_flow):
    """Al reanudar no se vuelven a llamar los LLM y se guarda el regex mostrado."""
    payload = _interrupt(await regex_flow(regex_flow.state))
    assert payload["kind"] == "validate_regex"
    assert payload["evidence"][0]["code"] == PROPOSED_REGEX
    assert payload["evidence"][1]["rows"][0] == ["Pérez Juan ; Gómez Ana", "Pérez Juan | Gómez Ana"]

    result = await regex_flow(Command(resume={"option_id": "accept"}))

    assert regex_flow.react.call_count == 1
    assert regex_flow.mapping.call_count == 1
    assert _saved_settings(result)["separator_regex"] == PROPOSED_REGEX
    regex_flow.save_regex.assert_called_once_with(PROPOSED_REGEX)
    assert _custom_patterns() == [PROPOSED_REGEX]
    assert result["source_crosswalk_draft"] is None


@pytest.mark.asyncio
async def test_edited_regex_must_compile(regex_flow):
    """Un regex editado que no compila vuelve a preguntar; uno válido es el que se guarda."""
    await regex_flow(regex_flow.state)

    payload = _interrupt(await regex_flow(Command(resume={"option_id": "edit", "values": {"regex": "(["}})))
    assert "no compila" in payload["feedback"]

    result = await regex_flow(Command(resume={"option_id": "edit", "values": {"regex": r"\s*;\s*|\s*&\s*"}}))

    assert regex_flow.react.call_count == 1
    assert _saved_settings(result)["separator_regex"] == r"\s*;\s*|\s*&\s*"


@pytest.mark.asyncio
async def test_rejected_regex_falls_back_to_literal_separator(regex_flow):
    """
    Al rechazar, se usa el separador literal '||' y no se guarda nada en la base
    de regex conocidos: ni el regex rechazado ni el separador del fallback.
    """
    await regex_flow(regex_flow.state)

    result = await regex_flow(Command(resume={"option_id": "reject"}))

    settings = _saved_settings(result)
    assert "separator_regex" not in settings
    assert settings["original_separator"] == "||"
    regex_flow.save_regex.assert_not_called()
    assert _custom_patterns() == []


@pytest.mark.asyncio
async def test_finalize_without_draft_is_a_no_op():
    """Sin borrador (el config ya se generó en el paso anterior), FinalizeSourceCrosswalkConfig no hace nada."""
    assert await finalize_source_crosswalk_config({"source_crosswalk_config": "/tmp/config.json"}) == {}
