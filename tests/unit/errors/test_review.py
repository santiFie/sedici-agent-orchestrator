"""
Tests unitarios de la fase F4 de H4: `HumanReview[T]` y `ErrorReview[<nodo>]`.

Los flujos completos de los HITL del pipeline están en test_dspace_import_flow.py
y test_hitl_resume_determinism.py. Acá se prueba la mecánica común en grafos
mínimos: opciones del catálogo, intención → destino, escalamiento al entrar,
`abort` genérico y presentador por defecto.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from packages.bulk_import.errors.contract import ErrorCategory, ErrorContract, merge_node_errors
from packages.bulk_import.errors.report import build_error, escalate
from packages.bulk_import.errors.review import OPERATOR_ABORTED, ErrorReview, key_value_presenter
from packages.bulk_import.nodes.dspace_target_node import CHANGE_COLLECTION


class _State(TypedDict, total=False):
    node_errors: Annotated[dict[str, ErrorContract], merge_node_errors]
    termination: dict
    dspace_collection: str
    calls: Annotated[list[str], operator.add]


def _flow(node: str, review: ErrorReview, initial: dict[str, Any]):
    """START → ErrorReview[node]; los destinos posibles solo registran que se llegó."""
    builder = StateGraph(_State)
    builder.add_node(review.node_name, review, destinations=review.destinations())
    for target in review.destinations():
        if target != END:
            builder.add_node(target, lambda state, name=target: {"calls": [name]})
            builder.add_edge(target, END)
    builder.add_edge(START, review.node_name)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t"}}

    first = graph.invoke({"calls": [], **initial}, config)

    def resume(option_id: str, values: dict | None = None) -> dict:
        graph.invoke(Command(resume={"option_id": option_id, "values": values or {}}), config)
        return graph.get_state(config).values

    return first["__interrupt__"][0].value, resume


_UNAVAILABLE = escalate(
    build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "El deduplicador no responde", detail="503"),
    ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted",
)


class TestErrorReviewFlow:

    def test_retry_later_clears_error_and_retries_the_node(self):
        """D30: el transitorio agotado ofrece "reintentar más tarde", que vuelve a correr el nodo."""
        payload, resume = _flow("Deduplicate", ErrorReview("Deduplicate"), {"node_errors": {"Deduplicate": _UNAVAILABLE}})

        assert (payload["kind"], payload["node"]) == ("error_review", "ErrorReview[Deduplicate]")
        assert [o["id"] for o in payload["options"]] == ["retry_later", "abort"]

        values = resume("retry_later")
        assert values["calls"] == ["Deduplicate"]
        assert values["node_errors"] == {}

    def test_abort_terminates_with_the_error_as_cause(self):
        _, resume = _flow("Deduplicate", ErrorReview("Deduplicate"), {"node_errors": {"Deduplicate": _UNAVAILABLE}})

        values = resume("abort")

        assert values["calls"] == []
        assert values["node_errors"] == {}
        termination = values["termination"]
        assert (termination["kind"], termination["code"], termination["phase"]) == (
            "human_abort", OPERATOR_ABORTED, "CrosswalkDedup",
        )
        assert termination["cause"].code == "DEDUP_SERVICE_UNAVAILABLE"

    def test_dry_run_outage_resumes_at_validation(self):
        """D21: tras un error de DryRunImport, se vuelve a validar el destino desde ValidateDspaceTarget."""
        err = escalate(
            build_error("DSPACE_UNAVAILABLE", "DryRunImport", "503", collection="c"),
            ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted",
        )
        review = ErrorReview("DryRunImport")
        _, resume = _flow("DryRunImport", review, {"node_errors": {"DryRunImport": err}})

        values = resume("retry_later")

        assert values["calls"] == ["ValidateDspaceTarget"]
        assert values["node_errors"] == {}


class TestErrorReviewSubject:

    def test_exhausted_agent_error_is_escalated_on_entry(self):
        """Nota de F2: el router no escribe el estado, así que ErrorReview registra el escalamiento."""
        err = ErrorContract(
            node="Deduplicate", code="DEDUP_DATA_REJECTED", category=ErrorCategory.AGENT_RECOVERABLE,
            message="rechazado",
        )
        subject = ErrorReview("Deduplicate").subject({"node_errors": {"Deduplicate": err}})

        assert subject.category is ErrorCategory.HUMAN_RECOVERABLE
        step = subject.escalations[-1]
        assert (step.by, step.reason) == ("ErrorReview[Deduplicate]", "agent_exhausted")

    def test_missing_error_is_a_bug(self):
        with pytest.raises(KeyError, match="no tiene un error abierto"):
            ErrorReview("Deduplicate").subject({"node_errors": {}})

    def test_option_without_handler_fails(self):
        """Una opción del catálogo sin OptionHandler es un error de cableado, no se ignora."""
        err = build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "x", collection="c")
        with pytest.raises(KeyError, match="change_collection"):
            ErrorReview("ValidateDspaceTarget").build_request({"node_errors": {"ValidateDspaceTarget": err}})

    def test_destinations(self):
        assert ErrorReview("DryRunImport").destinations() == ("DryRunImport", "ValidateDspaceTarget", END)
        assert ErrorReview("Deduplicate").destinations() == ("Deduplicate", END)


def test_key_value_presenter():
    err = build_error(
        "DSPACE_AUTH_REJECTED", "ValidateDspaceTarget", "x", collection="c", http_status=401, detail="Unauthorized",
    )
    key_values, detail = key_value_presenter(err, {})

    assert key_values.items == {"Code": "DSPACE_AUTH_REJECTED", "Nodo": "ValidateDspaceTarget", "collection": "c", "http_status": 401}
    assert detail.code == "Unauthorized"
