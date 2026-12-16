"""
Test de integración de punta a punta: DOAJ por el `CrosswalkDedupSubgraph` real hasta la reconciliación.

Verifica que las correcciones del `PreDedupSanitizer` lleguen a los metadatos
que se importan y que las del Deduplicador (claves de fila, placeholders) no:

- ninguna fila de `reconciled.csv` tiene `item_` en `doi` ni `"Desconocido"`;
- la columna de clave de fila (`dedup_row_id`) no llega al CSV reconciliado;
- `2021-May` llega como `2021-05`, también en las filas sin DOI (antes la
  corrección quedaba con `row_id="nan"` y no se aplicaba);
- las filas con fecha `"-"` quedan en `pending_to_review.csv`, que conserva lo
  que ya tenía;
- el CSV de `tests/data` no cambia;
- el flujo no pasa por ninguna revisión humana.

Requiere el backend de Crosswalk/Deduplicador (`make up`). El config de la
fuente viene en el estado: no se llama al LLM.
"""

from __future__ import annotations

import hashlib

import pandas as pd
import pytest

from tests.integration.subgraphs.crosswalk_dedup_harness import (
    DOAJ_CONFIG,
    DOAJ_CSV,
    REVIEW_NODE,
    build_pipeline,
    requires_backend,
)

pytestmark = [pytest.mark.integration, requires_backend]


def _read(path: str) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


@pytest.mark.asyncio
async def test_doaj_corrections_reach_the_reconciled_metadata(monkeypatch, tmp_path):
    original_hash = hashlib.sha256(DOAJ_CSV.read_bytes()).hexdigest()
    run = await build_pipeline(monkeypatch, tmp_path / "doaj", DOAJ_CSV, DOAJ_CONFIG)
    # Algo que dejó una etapa anterior (la curación) en la cuarentena
    pending_path = tmp_path / "doaj" / "pending_to_review.csv"
    pd.DataFrame([{"title": "De la curación", "quarantine_reason": "Curación"}]).to_csv(pending_path, index=False)
    run.state["pending_to_review_csv_path"] = str(pending_path)

    values = await run(run.state)

    assert run.interrupt is None
    assert REVIEW_NODE not in run.visited
    assert {"PreDedupSanitizer", "Deduplicate", "MetadataReconciliation"} <= set(run.visited)
    assert values["pipeline_status"] == "completed"
    assert values.get("node_errors", {}) == {}

    source = _read(str(DOAJ_CSV))
    reconciled = _read(values["reconciled_csv_path"])
    assert values["dedup_row_id_column"] not in reconciled.columns
    assert not reconciled["doi"].str.startswith("item_").any()
    assert not reconciled.isin(["Desconocido"]).any().any()
    assert set(reconciled["doi"]) <= set(source["doi"])

    # Las fechas `YYYY-Mes` se normalizan en todas las filas importadas, con DOI o sin él
    assert source["id_doaj"].is_unique and reconciled["id_doaj"].is_unique
    textual = source[source["date"].str.fullmatch(r"\d{4}-[A-Z][a-z]+")].set_index("id_doaj")
    imported = reconciled.set_index("id_doaj").loc[lambda df: df.index.isin(textual.index)]
    assert (textual.loc[imported.index, "doi"] == "").any(), "el caso real incluye filas sin DOI"
    assert (textual.loc[imported.index, "doi"] != "").any()
    assert imported["date"].str.fullmatch(r"\d{4}-\d{2}").all()
    may = textual[textual["date"] == "2021-May"].index.intersection(imported.index)
    assert not may.empty and set(imported.loc[may, "date"]) == {"2021-05"}
    assert not reconciled["date"].isin(["-"]).any()

    # Cuarentena: las filas sin fecha se agregan a lo que ya había
    pending = _read(values["pending_to_review_csv_path"])
    assert pending.iloc[0]["title"] == "De la curación"
    assert (pending["quarantine_reason"] == "Sin fecha").sum() == (source["date"] == "-").sum()
    assert len(reconciled) + len(pending) - 1 <= len(source)

    assert hashlib.sha256(DOAJ_CSV.read_bytes()).hexdigest() == original_hash
