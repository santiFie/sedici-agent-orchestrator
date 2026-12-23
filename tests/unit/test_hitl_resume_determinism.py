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

import packages.bulk_import.nodes.source_to_generic.helpers as source_helpers
import packages.bulk_import.nodes.source_to_generic.node as source_module
from packages.bulk_import.errors.review import ErrorReview
from packages.bulk_import.nodes.dedup_review import DEDUP_REVIEW_OPTIONS, dedup_rejection_presenter
from packages.bulk_import.nodes.source_to_generic.node import (
    SourceToGenericCrosswalkGenerator,
    finalize_source_crosswalk_config,
    generate_source_crosswalk_config,
    review_separator_regex,
)
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.state import State
from packages.bulk_import.subgraphs.crosswalk_dedup import route_post_source_crosswalk


def _interrupt(result: dict):
    """Payload del interrupt pendiente, o None si el grafo terminó."""
    interrupts = result.get("__interrupt__")
    return interrupts[0].value if interrupts else None


# ---------------------------------------------------------------------------
# ErrorReview[Deduplicate]: CSV rechazado por el Deduplicador
# ---------------------------------------------------------------------------

_VALID_CSV = "id,title,author,date,type\n1,Uno,Perez,2020,Articulo\n2,Dos,Gomez,2021,Articulo\n"


@pytest.fixture
def dedup_review_flow(tmp_path):
    """
    ErrorReview[Deduplicate] real, con las copias del sanitizer en `tmp_path`.
    `Deduplicate` es un stub que registra cuántas veces se reintentó.
    """
    retries: list[dict] = []
    review = ErrorReview("Deduplicate", options=DEDUP_REVIEW_OPTIONS, presenters={"dedup_rejection": dedup_rejection_presenter})
    builder = StateGraph(State)
    builder.add_node(review.node_name, review, destinations=review.destinations())

    def deduplicate_stub(state):
        retries.append(dict(state))
        return {}

    builder.add_node("Deduplicate", deduplicate_stub)  # destino de RETRY; acá solo termina el flujo
    builder.add_edge(START, review.node_name)
    builder.add_edge("Deduplicate", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "h3-dedup"}}

    for name in ("dedup_source.csv", "dedup_sedici.csv"):
        (tmp_path / name).write_text(_VALID_CSV, encoding="utf-8")

    async def run(value):
        return await graph.ainvoke(value, config)

    def state(file: str = "csv_file2") -> dict:
        detail = f'{{"error": "En {file} (fila 2): el campo obligatorio \'title\' no puede estar vacío."}}'
        return {
            "node_errors": {"Deduplicate": build_error(
                "DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado",
                detail=detail, file=file, row=2, field="title",
            )},
            "source_name": "scopus",
            "generic_source_csv_path": str(tmp_path / "generic_source.csv"),
            "generic_sedici_csv_path": str(tmp_path / "generic_sedici.csv"),
            "dedup_source_csv_path": str(tmp_path / "dedup_source.csv"),
            "dedup_sedici_csv_path": str(tmp_path / "dedup_sedici.csv"),
        }

    run.retries = retries
    run.state = state
    run.tmp_path = tmp_path
    return run


@pytest.mark.asyncio
async def test_rejected_csv_review_offers_manual_csv_without_an_agent(dedup_review_flow):
    payload = _interrupt(await dedup_review_flow(dedup_review_flow.state()))
    assert payload["kind"] == "error_review"
    assert [o["id"] for o in payload["options"]] == ["provide_manual_csv", "abort"]
    titles = [block["title"] for block in payload["evidence"]]
    assert titles == ["Rechazo del Deduplicador", "Fila 2 tal como se envió", "Mensaje del Deduplicador"]


@pytest.mark.asyncio
async def test_manual_csv_field_is_marked_as_file(dedup_review_flow):
    """`csv_path` lleva format "file-path" para que la web lo muestre como subida de archivo (D9)."""
    payload = _interrupt(await dedup_review_flow(dedup_review_flow.state()))
    manual = next(o for o in payload["options"] if o["id"] == "provide_manual_csv")
    assert manual["fields_schema"]["properties"]["csv_path"]["format"] == "file-path"


@pytest.mark.asyncio
async def test_abort_is_never_discarded(dedup_review_flow):
    await dedup_review_flow(dedup_review_flow.state())

    result = await dedup_review_flow(Command(resume={"option_id": "abort"}))

    assert dedup_review_flow.retries == []
    # Desde H4 el abort es una finalización human_abort, no un error abierto
    assert (result["termination"]["kind"], result["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert "Deduplicate" not in result["node_errors"]


@pytest.mark.asyncio
async def test_missing_manual_csv_asks_again(dedup_review_flow):
    """Un CSV manual inexistente vuelve a preguntar en lugar de lanzar FileNotFoundError (H8)."""
    await dedup_review_flow(dedup_review_flow.state())

    payload = _interrupt(await dedup_review_flow(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": str(dedup_review_flow.tmp_path / "no_existe.csv")},
    })))

    assert payload["kind"] == "error_review"
    assert "no existe" in payload["feedback"]
    assert dedup_review_flow.retries == []


@pytest.mark.asyncio
async def test_manual_csv_replaces_the_dedup_copy_of_the_rejected_file(dedup_review_flow):
    """El CSV corregido reemplaza la copia que se envía (la del archivo rechazado), no los metadatos."""
    tmp_path = dedup_review_flow.tmp_path
    manual_csv = tmp_path / "corregido.csv"
    corrected = _VALID_CSV.replace("Dos", "Dos corregido")
    manual_csv.write_text(corrected, encoding="utf-8")

    await dedup_review_flow(dedup_review_flow.state("csv_file1"))
    result = await dedup_review_flow(Command(resume={
        "option_id": "provide_manual_csv", "values": {"csv_path": str(manual_csv)},
    }))

    assert (tmp_path / "dedup_sedici.csv").read_text(encoding="utf-8") == corrected
    assert (tmp_path / "dedup_source.csv").read_text(encoding="utf-8") == _VALID_CSV
    assert not (tmp_path / "generic_sedici.csv").exists()
    assert "Deduplicate" not in result["node_errors"]
    assert len(dedup_review_flow.retries) == 1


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


def test_save_custom_regex_creates_parent_directory(monkeypatch, tmp_path):
    """Con CUSTOM_REGEX_FILE apuntando a un volumen nuevo, se crea la carpeta padre antes de escribir."""
    target = tmp_path / "shared" / "custom_regexes.json"
    monkeypatch.setattr(source_helpers, "CUSTOM_REGEX_FILE", target)
    source_helpers.save_custom_regex(r"\s*;\s*")
    assert target.is_file()
    with open(target, encoding="utf-8") as fh:
        assert [entry["pattern"] for entry in json.load(fh)] == [r"\s*;\s*"]
