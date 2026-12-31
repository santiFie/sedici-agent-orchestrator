"""
Qué pasa si AIRA falla, en el grafo compilado con checkpointer (spec 019, D5 y D6).

El subgrafo de enriquecimiento real corre dentro de una raíz y un nivel intermedio, como en el pipeline:
la pausa tiene que llegar a la raíz y, al seguir, el lote tiene que continuar en el nodo del padre.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import httpx
import pandas as pd
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy

import packages.bulk_import.errors.profiles as profiles
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.errors.wiring import add_error_edges
from packages.bulk_import.state import State
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph
from tests.fixtures.fake_aira import FakeAira

_DOWN = httpx.ConnectError("conexión rechazada")


@pytest.fixture
def aira():
    fake = FakeAira(works={f"D{i}": {"authors": [f"Autor {i}"]} for i in range(60)})
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", fake.client):
        yield fake


@pytest.fixture
def pipeline(aira, tmp_path, monkeypatch):
    """`run(value)` corre o reanuda el mismo thread. `run.after` cuenta cuántas veces siguió el lote."""
    fast = RetryPolicy(max_attempts=3, initial_interval=0.0, backoff_factor=1.0, jitter=False, retry_on=is_transient)
    monkeypatch.setattr(profiles, "RETRY_POLICIES", MappingProxyType({
        kind: fast if policy else None for kind, policy in profiles.RETRY_POLICIES.items()
    }))
    path = tmp_path / "generic.csv"
    rows = [{"id": str(i), "title": f"T{i}", "author": "", "date": "2020", "type": "Articulo", "doi": f"D{i}"} for i in range(60)]
    pd.DataFrame(rows).to_csv(path, index=False)

    async def build():
        async def next_node(state: State) -> dict:
            run.after += 1
            return {}

        middle = StateGraph(State)
        middle.add_node("EnrichmentSubgraph", await build_enrichment_subgraph())
        middle.add_node("MapSediciToGeneric", next_node)
        middle.add_edge(START, "EnrichmentSubgraph")
        add_error_edges(middle, "EnrichmentSubgraph", "MapSediciToGeneric")
        middle.add_edge("MapSediciToGeneric", END)
        root = StateGraph(State)
        root.add_node("CrosswalkDedupSubgraph", middle.compile())
        root.add_edge(START, "CrosswalkDedupSubgraph")
        root.add_edge("CrosswalkDedupSubgraph", END)
        graph = root.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "aira"}}

        async def run(value: Any) -> dict:
            result = await graph.ainvoke(value, config)
            return {**graph.get_state(config).values, "__interrupt__": result.get("__interrupt__")}

        run.after = 0
        run.path = path
        run.state = {"generic_source_csv_path": str(path), "enrichment_enabled": True, "node_errors": {}}
        return run

    return build


def _question(values: dict) -> dict:
    return values["__interrupt__"][0].value


def _authors(path) -> list[str]:
    return list(pd.read_csv(path, dtype=str, keep_default_na=False)["author"])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, base_url, code, options, requests", [
    # Transitorio: tres intentos antes de preguntar
    (_DOWN, "http://aira.test", "ENRICHMENT_SERVICE_UNAVAILABLE", ["retry_later", "continue_without_aira", "abort"], 3),
    (503, "http://aira.test", "ENRICHMENT_SERVICE_UNAVAILABLE", ["retry_later", "continue_without_aira", "abort"], 3),
    (500, "http://aira.test", "ENRICHMENT_SERVICE_FAILED", ["retry_later", "continue_without_aira", "abort"], 1),
    # Reintentar daría lo mismo
    (422, "http://aira.test", "ENRICHMENT_CONTRACT_ERROR", ["continue_without_aira", "abort"], 1),
    (404, "http://aira.test", "ENRICHMENT_CONTRACT_ERROR", ["continue_without_aira", "abort"], 1),
    (401, "http://aira.test", "ENRICHMENT_CONTRACT_ERROR", ["continue_without_aira", "abort"], 1),
    (None, "", "ENRICHMENT_NOT_CONFIGURED", ["continue_without_aira", "abort"], 0),
])
async def test_each_failure_pauses_with_its_options(aira, pipeline, failure, base_url, code, options, requests):
    aira.failures = [failure] * 5
    run = await pipeline()
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", lambda: aira.client(base_url)):
        question = _question(await run(run.state))
    assert question["node"] == "ErrorReview[EnrichMetadata]"
    assert [option["id"] for option in question["options"]] == options
    details = question["evidence"][0]["items"]
    assert (details["Code"], details["path"]) == (code, str(run.path))
    assert details.get("http_status") == (failure if isinstance(failure, int) else None)
    assert (len(aira.enrich_calls), run.after) == (requests, 0)


@pytest.mark.asyncio
async def test_retry_resumes_from_the_failed_batch(aira, pipeline):
    """60 filas son dos tandas: la primera ya respondida no se repite. Puede volver a pausar."""
    aira.failures = [None, *[_DOWN] * 6]
    run = await pipeline()
    _question(await run(run.state))
    _question(await run(Command(resume={"option_id": "retry_later"})))
    values = await run(Command(resume={"option_id": "retry_later"}))

    assert [len(call) for call in aira.enrich_calls] == [50, *[10] * 7]
    assert _authors(run.path) == [f"Autor {i}" for i in range(60)]
    assert values["enrichment_stats"]["enriched"] == 60
    assert (run.after, values["node_errors"], values["__interrupt__"]) == (1, {}, None)
    outcomes = [(event.level, event.outcome) for event in values["recovery_events"]]
    assert outcomes.count((2, "retried")) == 2 and outcomes[-1] == (2, "resolved")


@pytest.mark.asyncio
async def test_continue_leaves_the_batch_as_it_came(aira, pipeline):
    """No se aplican las tandas que AIRA respondió: el lote queda enriquecido o no, sin puntos medios."""
    aira.failures = [None, *[_DOWN] * 3]
    run = await pipeline()
    before = run.path.read_bytes()
    _question(await run(run.state))
    values = await run(Command(resume={"option_id": "continue_without_aira"}))

    assert run.path.read_bytes() == before
    assert values["enrichment_stats"] == {"total": 60, "omitted": 60}
    assert values["enrichment_results_path"] is values["enrichment_suggestions_path"] is None
    assert aira.resolve_calls == []
    assert (run.after, values["node_errors"], values.get("termination")) == (1, {}, None)
    assert [event.outcome for event in values["recovery_events"] if event.level == 2] == ["reported", "continued"]


@pytest.mark.asyncio
async def test_abort_ends_the_phase(aira, pipeline):
    aira.failures = [500]
    run = await pipeline()
    _question(await run(run.state))
    values = await run(Command(resume={"option_id": "abort"}))
    assert (values["termination"]["code"], values["termination"]["cause"].code) == (
        "OPERATOR_ABORTED", "ENRICHMENT_SERVICE_FAILED",
    )
    assert run.after == 0


@pytest.fixture
def without_date(pipeline):
    """El mismo lote, con una fila más: sin fecha ni DOI. `EnrichMetadata` completa 60; se busca la última."""
    async def build():
        run = await pipeline()
        df = pd.read_csv(run.path, dtype=str, keep_default_na=False)
        df.loc[len(df)] = {"id": "x", "title": "Sin fecha", "author": "A", "date": "", "type": "Articulo", "doi": ""}
        df.to_csv(run.path, index=False)
        return run

    return build


@pytest.mark.asyncio
async def test_suggestions_failure_can_be_retried(aira, without_date):
    aira.failures = [None, None, *[_DOWN] * 3]
    run = await without_date()
    question = _question(await run(run.state))
    assert question["node"] == "ErrorReview[SuggestMatches]"
    assert [(option["id"], option["label"]) for option in question["options"]][1] == (
        "continue_without_aira", "Seguir sin sugerencias",
    )
    assert question["evidence"][0]["items"]["Code"] == "ENRICHMENT_SERVICE_UNAVAILABLE"

    values = await run(Command(resume={"option_id": "retry_later"}))
    assert (len(aira.enrich_calls), len(aira.resolve_calls)) == (2, 4)  # no vuelve a enriquecer
    assert values["suggestion_stats"]["searched"] == 1
    assert (run.after, values["node_errors"]) == (1, {})


@pytest.mark.asyncio
async def test_continue_without_suggestions_keeps_what_was_confirmed(aira, without_date):
    aira.failures = [None, None, 422]
    run = await without_date()
    question = _question(await run(run.state))
    assert [option["id"] for option in question["options"]] == ["continue_without_aira", "abort"]
    values = await run(Command(resume={"option_id": "continue_without_aira"}))

    assert _authors(run.path) == [*(f"Autor {i}" for i in range(60)), "A"]
    assert (values["enrichment_stats"]["enriched"], values["suggestion_stats"]) == (60, {"omitted": 1})
    assert values["enrichment_results_path"] and values["enrichment_suggestions_path"] is None
    assert (run.after, values["node_errors"], values.get("termination")) == (1, {}, None)


@pytest.mark.asyncio
async def test_abort_from_the_suggestions(aira, without_date):
    aira.failures = [None, None, 500]
    run = await without_date()
    _question(await run(run.state))
    values = await run(Command(resume={"option_id": "abort"}))
    assert (values["termination"]["code"], values["termination"]["cause"].code, run.after) == (
        "OPERATOR_ABORTED", "ENRICHMENT_SERVICE_FAILED", 0,
    )


@pytest.mark.asyncio
async def test_unexpected_errors_are_not_hidden(aira, pipeline):
    """Un bug no pausa ni se cuenta: rompe la ejecución (nivel 3)."""
    aira.failures = [KeyError("bug")]
    run = await pipeline()
    with pytest.raises(KeyError):
        await run(run.state)
