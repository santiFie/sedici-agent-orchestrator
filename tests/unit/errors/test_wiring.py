"""
Tests unitarios de la fase F5 de H4: el cableado de los subgrafos respeta los perfiles.

Para cada nodo de los cuatro subgrafos compilados se verifica que tenga la
`RetryPolicy` de su perfil y que lleve el `error_handler` solo si es una hoja que
sabe clasificar (D8, D27). Los flujos de escalamiento completos están en F6.
"""

from __future__ import annotations

import pytest

from packages.bulk_import.errors.profiles import get_profile, reviewed_node
from packages.bulk_import.subgraphs.crosswalk_dedup import build_crosswalk_dedup_subgraph
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph
from packages.bulk_import.subgraphs.export import build_export_subgraph
from packages.bulk_import.subgraphs.ingest import build_ingest_subgraph

_HANDLER_PREFIX = "__error_handler__"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "build",
    [build_ingest_subgraph, build_crosswalk_dedup_subgraph, build_enrichment_subgraph, build_export_subgraph],
    ids=["ingest", "crosswalk_dedup", "enrichment", "export"],
)
async def test_nodes_follow_their_profiles(build):
    subgraph = await build()
    nodes = subgraph.builder.nodes

    for name, spec in nodes.items():
        if name.startswith("__") or reviewed_node(name):
            continue
        profile = get_profile(name)
        assert spec.retry_policy == profile.retry_policy, name
        assert (spec.error_handler_node is not None) == profile.handles_errors, name


@pytest.mark.asyncio
async def test_classifying_leaves_have_handlers():
    """Los nodos con clasificador (D12) quedaron con su error_handler en el grafo real."""
    crosswalk = (await build_crosswalk_dedup_subgraph()).builder.nodes
    export = (await build_export_subgraph()).builder.nodes

    for nodes, name in [
        (crosswalk, "MapSourceToGeneric"), (crosswalk, "MapSediciToGeneric"),
        (crosswalk, "Deduplicate"), (export, "MapToSediciFormat"),
    ]:
        assert nodes[name].error_handler_node == f"{_HANDLER_PREFIX}{name}"


@pytest.mark.asyncio
async def test_pivot_and_subgraph_nodes_are_never_retried():
    crosswalk = (await build_crosswalk_dedup_subgraph()).builder.nodes
    export = (await build_export_subgraph()).builder.nodes

    assert export["ImportToDspace"].retry_policy is None
    assert crosswalk["EnrichmentSubgraph"].retry_policy is None
    assert crosswalk["EnrichmentSubgraph"].error_handler_node is None
