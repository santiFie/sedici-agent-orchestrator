"""
Columnas `inferred_*` que el agente de crosswalk agrega a la fuente por DOI (spec 019).

Es el tercer uso de AIRA, además del enriquecimiento del lote y del curador. Si AIRA falla no se pausa: el
agente recibe el error y sigue con las columnas de la fuente.
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from packages.bulk_import.nodes.source_to_generic.helpers import enrich_source_by_doi
from packages.bulk_import.nodes.source_to_generic.node import SourceToGenericCrosswalkGenerator
from packages.clients.errors import ServiceUnavailable
from tests.fixtures.fake_aira import FakeAira

HARRIS = {"title": "Array programming", "authors": ["Charles R. Harris", "K. Millman"], "year": 2020, "document_type": "article"}


@pytest.fixture
def aira():
    fake = FakeAira(works={"10.1/a": HARRIS, "10.1/c": {"status": "ERROR"}})
    with patch("packages.bulk_import.nodes.source_to_generic.helpers.aira_client", fake.client):
        yield fake


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source.csv"
    pd.DataFrame({
        "Clave": ["1", "2", "3", "4", "5"], "Item DOI": ["10.1/a", "10.1/b", "", " 10.1/a ", "10.1/c"],
    }).to_csv(path, index=False, sep=";")
    return path


def _read(path) -> pd.DataFrame:
    return pd.read_csv(path, sep=";", dtype=str, keep_default_na=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["Item DOI", "item doi", "DOI"])
async def test_each_row_gets_the_data_of_its_doi(aira, source, tmp_path, column):
    before = source.read_bytes()
    added, path, samples = await enrich_source_by_doi(
        str(source), column, ["author", "date"], str(tmp_path / "augmented.csv"),
    )
    df = _read(path)
    assert added == ["inferred_author", "inferred_date"]
    assert list(df["inferred_author"]) == ["Charles R. Harris || K. Millman", "", "", "Charles R. Harris || K. Millman", ""]
    assert list(df["inferred_date"]) == ["2020", "", "", "2020", ""]
    assert list(df["Clave"]) == ["1", "2", "3", "4", "5"]
    assert samples["date"] == ["2020"]
    assert aira.queries == ["10.1/a", "10.1/b", "10.1/c"]  # cada DOI, una vez
    assert source.read_bytes() == before and aira.closed


@pytest.mark.asyncio
async def test_failure_writes_nothing(aira, source, tmp_path):
    aira.failures = [httpx.ConnectError("caída")]
    with pytest.raises(ServiceUnavailable):
        await enrich_source_by_doi(str(source), "Item DOI", "type", str(tmp_path / "augmented.csv"))
    assert not (tmp_path / "augmented.csv").exists()


@pytest.mark.asyncio
async def test_missing_column(aira, tmp_path):
    path = tmp_path / "x.csv"
    pd.DataFrame({"id": ["1"], "title": ["T"]}).to_csv(path, index=False)
    with pytest.raises(ValueError, match="no encontrada"):
        await enrich_source_by_doi(str(path), "DOI")
    assert aira.clients == []


@pytest.mark.asyncio
async def test_the_agent_sees_the_result_or_the_error(aira, source):
    """La tool nunca corta el nodo: con AIRA caída, el agente sigue con el CSV original."""
    generator = SourceToGenericCrosswalkGenerator()
    state = {"source_csv_path": str(source), "source_name": "demo"}
    context = generator.prepare_context(state)
    (tool,) = generator.get_extra_tools(context)
    args = {"doi_column": "Item DOI", "target_fields": ["title"]}

    aira.failures = [httpx.ConnectError("caída")]
    assert "Error consultando los catálogos" in await tool.ainvoke(args)
    assert (context["csv_path"], state["source_csv_path"]) == (str(source), str(source))

    answer = await tool.ainvoke(args)
    assert "left='inferred_title', replace='title'" in answer
    assert state["source_csv_path"] == context["csv_path"] != str(source)
    assert list(_read(state["source_csv_path"])["inferred_title"])[0] == "Array programming"
