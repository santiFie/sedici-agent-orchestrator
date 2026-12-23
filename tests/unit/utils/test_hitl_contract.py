"""
Tests unitarios del contrato único de HITL (packages/bulk_import/utils/hitl.py).

Verifican que la pregunta (`HitlRequest`) sea JSON-serializable y autodescriptiva,
que la respuesta (`HitlResponse`) se valide contra el esquema de la opción
elegida y que `ask_human` vuelva a preguntar ante una respuesta inválida (H8).
También comprueban que los HITL del pipeline cumplen el contrato.
No requieren Docker ni LLM.
"""

import json
import operator
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.bulk_import.errors.report import build_error
from packages.bulk_import.errors.review import ErrorReview
from packages.bulk_import.nodes.dspace_target_node import CHANGE_COLLECTION
from packages.bulk_import.nodes.import_node import approve_import
from packages.bulk_import.state import ImportApproval
from packages.bulk_import.utils.hitl import (
    HitlOption,
    HitlRequest,
    HitlResponse,
    KeyValueBlock,
    TableBlock,
    ask_human,
    hitl_json_schemas,
    validate_response,
)

VALID_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"


class _NameFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)


def _request(**overrides: Any) -> HitlRequest:
    fields: dict[str, Any] = {
        "kind": "test_review",
        "node": "TestNode",
        "title": "Pregunta de prueba",
        "summary": "Elegí una opción.",
        "options": [
            HitlOption(id="ok", label="Aceptar", intent="primary"),
            HitlOption(id="rename", label="Renombrar", fields=_NameFields),
        ],
    }
    return HitlRequest(**{**fields, **overrides})


# ---------------------------------------------------------------------------
# HitlRequest
# ---------------------------------------------------------------------------

def test_payload_is_json_serializable_and_describes_option_fields():
    """El payload viaja por la API: tiene que ser JSON y traer el JSON Schema de cada opción."""
    payload = _request().to_payload()

    json.dumps(payload)
    assert payload["schema_version"] == "1"
    assert "fields" not in payload["options"][0]
    assert payload["options"][0]["fields_schema"] is None
    assert payload["options"][1]["fields_schema"]["required"] == ["name"]


def test_repeated_option_ids_are_rejected():
    with pytest.raises(ValidationError):
        _request(options=[HitlOption(id="ok", label="A"), HitlOption(id="ok", label="B")])


def test_request_without_options_is_rejected():
    with pytest.raises(ValidationError):
        _request(options=[])


def test_table_rows_must_match_columns():
    with pytest.raises(ValidationError):
        TableBlock(title="Muestras", columns=["original", "tokens"], rows=[["a"]])


def test_unknown_evidence_type_is_rejected():
    """La evidencia es un vocabulario cerrado: el frontend solo conoce esos bloques."""
    with pytest.raises(ValidationError):
        _request(evidence=[{"type": "chart", "title": "x"}])


def test_json_schemas_cover_request_and_response():
    schemas = hitl_json_schemas()

    assert "fields_schema" in json.dumps(schemas["request"])
    assert set(schemas["response"]["properties"]) == {"option_id", "values"}


# ---------------------------------------------------------------------------
# validate_response
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw",
    [
        "ok",                                                   # no es un dict
        {"action": "ok"},                                       # formato viejo
        {"option_id": "ok", "extra": 1},                        # campo extra en la respuesta
        {"option_id": "missing"},                               # opción inexistente
        {"option_id": "ok", "values": {"name": "x"}},           # la opción no lleva campos
        {"option_id": "rename"},                                # faltan campos
        {"option_id": "rename", "values": {"name": ""}},        # campo inválido
        {"option_id": "rename", "values": {"name": "x", "y": 1}},  # campo fuera de la lista blanca
    ],
)
def test_invalid_responses_return_a_reason(raw):
    result = validate_response(_request(), raw)

    assert isinstance(result, str) and result


def test_valid_responses_are_normalized():
    assert validate_response(_request(), {"option_id": "ok"}) == HitlResponse(option_id="ok")
    assert validate_response(_request(), {"option_id": "rename", "values": {"name": "nuevo"}}) == HitlResponse(
        option_id="rename", values={"name": "nuevo"},
    )


# ---------------------------------------------------------------------------
# ask_human dentro de un grafo compilado
# ---------------------------------------------------------------------------

class _State(TypedDict, total=False):
    answers: Annotated[list, operator.add]


def _ask_node(_state: _State) -> dict[str, Any]:
    response = ask_human(_request())
    return {"answers": [response.model_dump()]}


@pytest.fixture
def ask_flow():
    builder = StateGraph(_State)
    builder.add_node("Ask", _ask_node)
    builder.add_edge(START, "Ask")
    builder.add_edge("Ask", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "hitl-contract"}}
    return lambda value: graph.invoke(value, config)


def test_ask_human_reasks_with_feedback_until_valid(ask_flow):
    first = ask_flow({"answers": []})["__interrupt__"][0].value
    assert first["feedback"] is None

    second = ask_flow(Command(resume={"option_id": "rename"}))["__interrupt__"][0].value
    assert second["kind"] == "test_review"
    assert "rename" in second["feedback"]

    result = ask_flow(Command(resume={"option_id": "rename", "values": {"name": "nuevo"}}))
    assert "__interrupt__" not in result
    assert result["answers"] == [{"option_id": "rename", "values": {"name": "nuevo"}}]


# ---------------------------------------------------------------------------
# HITL del pipeline
# ---------------------------------------------------------------------------

_TARGET_STATE = {
    "dspace_collection": "123456789/5",
    "node_errors": {"ValidateDspaceTarget": build_error(
        "DSPACE_COLLECTION_INVALID", "ValidateDspaceTarget", "UUID inválido.", collection="123456789/5",
    )},
}
_APPROVAL_STATE = {
    "import_approval": ImportApproval(
        collection=VALID_COLLECTION, process_id="7", item_count=3, saf_path="/tmp/saf", log_summary="OK",
    ),
}
_TARGET_REVIEW = ErrorReview("ValidateDspaceTarget", options=[CHANGE_COLLECTION])


@pytest.mark.parametrize(
    "request_",
    [_TARGET_REVIEW.build_request(_TARGET_STATE), approve_import.build_request(_APPROVAL_STATE)],
    ids=["dspace_target_review", "approve_import"],
)
def test_pipeline_hitls_follow_the_contract(request_):
    """Cada HITL del pipeline produce un payload que se puede reconstruir desde el JSON."""
    payload = request_.to_payload()

    json.dumps(payload)
    assert HitlRequest.model_validate(payload).kind == request_.kind


def test_error_review_options_come_from_the_catalog():
    """D14: una colección inválida ofrece cambiarla o cancelar, no "reintentar"."""
    assert [o.id for o in _TARGET_REVIEW.build_request(_TARGET_STATE).options] == ["change_collection", "abort"]


def test_approve_import_shows_the_dry_run_evidence():
    """D26: el operador ve la evidencia del dry-run antes de la acción pivot."""
    request_ = approve_import.build_request(_APPROVAL_STATE)
    blocks = {block.title: block for block in request_.evidence}
    items = blocks["Importación"].items
    assert (items["Ítems a importar"], items["Proceso del dry-run"]) == (3, "7")
    assert "Resumen del lote" in blocks
    assert blocks["Log del dry-run"].code == "OK"


def test_change_collection_normalizes_the_uuid():
    """El UUID se valida en la respuesta y llega al estado en su forma canónica."""
    request_ = _TARGET_REVIEW.build_request(_TARGET_STATE)

    assert isinstance(
        validate_response(request_, {"option_id": "change_collection", "values": {"collection": "no-es-uuid"}}), str,
    )
    result = validate_response(
        request_, {"option_id": "change_collection", "values": {"collection": VALID_COLLECTION.upper()}},
    )
    assert result.values == {"collection": VALID_COLLECTION}
