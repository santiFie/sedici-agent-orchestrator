"""
Tests unitarios para el nodo GenerateSafToImport (packages/bulk_import/nodes/saf_node.py).

El nodo solo adapta `write_saf`, que se prueba en `tests/unit/transforms/test_saf.py`. Acá se verifica
qué rutas le pasa y cómo termina el subgrafo de exportación ante cada tipo de falla.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import packages.bulk_import.subgraphs.export as export_module
from packages.bulk_import.nodes.saf_node import generate_saf_to_import


@pytest.fixture
def state(tmp_path: Path) -> dict:
    return {
        "sedici_ready_csv_path": str(tmp_path / "sedici_ready.csv"),
        "saf_output_path": str(tmp_path / "saf_output"),
    }


@pytest.fixture
def run_export(monkeypatch, state: dict):
    """Ejecuta el subgrafo de exportación con `GenerateSafToImport` real y los demás nodos como dobles."""
    async def run(real_corrections: bool = False) -> tuple[dict, list[str]]:
        calls: list[str] = []

        def stub(name: str, update: dict | None = None):
            async def node(state: dict) -> dict:
                calls.append(name)
                return update or {}
            return node

        stubs = ["generate_sedici_target_crosswalk_config", "map_to_sedici_format"]
        for attr in stubs if real_corrections else [*stubs, "metadata_corrections"]:
            monkeypatch.setattr(export_module, attr, stub(attr))
        # Corta acá: lo que sigue (dry-run, aprobación) no es parte de este test
        stop = {"termination": {"kind": "human_abort", "code": "FIN_DEL_TEST"}}
        monkeypatch.setattr(export_module, "validate_dspace_target", stub("validate_dspace_target", stop))

        subgraph = await export_module.build_export_subgraph()
        return await subgraph.ainvoke(state), calls

    return run


def test_generates_the_package_from_the_state_paths(state: dict):
    Path(state["sedici_ready_csv_path"]).write_text("dc.title[es],dc.type\nA,Libro\nB,Tesis\n", encoding="utf-8")
    assert generate_saf_to_import(state) == {}
    assert sorted(path.name for path in Path(state["saf_output_path"]).iterdir()) == ["item_001", "item_002"]


@pytest.mark.asyncio
async def test_generated_package_reaches_dspace_validation(run_export, state: dict):
    Path(state["sedici_ready_csv_path"]).write_text("dc.title\nA\n", encoding="utf-8")
    _, calls = await run_export()
    assert calls[-1] == "validate_dspace_target"


@pytest.mark.asyncio
@pytest.mark.parametrize("content, expected", [
    (None, "No existe el CSV"),
    ("dc.title\n", "no tiene registros"),
    ("files,dc.title\n,A\nfalta.pdf,B\n", "item_002: no existe el adjunto 'falta.pdf'"),
])
async def test_expected_failure_ends_the_run_before_dspace(run_export, state: dict, content, expected):
    if content is not None:
        Path(state["sedici_ready_csv_path"]).write_text(content, encoding="utf-8")

    result, calls = await run_export()

    termination = result["termination"]
    assert (termination["kind"], termination["code"]) == ("fatal", "SAF_GENERATION_FAILED")
    assert expected in termination["message"]
    assert termination["cause"].context["csv_path"] == state["sedici_ready_csv_path"]
    assert "validate_dspace_target" not in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "dc.title,dc.type\nA,Libro,sobra\n"])
async def test_unreadable_csv_ends_the_run_in_the_corrections(run_export, state: dict, content):
    """Con `MetadataCorrections` real, un CSV que no se puede leer corta antes de generar el SAF."""
    if content is not None:
        Path(state["sedici_ready_csv_path"]).write_text(content, encoding="utf-8")

    result, calls = await run_export(real_corrections=True)

    termination = result["termination"]
    assert (termination["kind"], termination["code"]) == ("fatal", "CSV_UNREADABLE")
    assert termination["node"] == "MetadataCorrections"
    assert termination["cause"].context["path"] == state["sedici_ready_csv_path"]
    assert not Path(state["saf_output_path"]).exists()
    assert "validate_dspace_target" not in calls


@pytest.mark.asyncio
async def test_bug_breaks_the_run(run_export, monkeypatch):
    """Un error no previsto no se disfraza de `SAF_GENERATION_FAILED` (FR-012)."""
    def bug(*args):
        raise ValueError("bug")

    monkeypatch.setattr("packages.bulk_import.nodes.saf_node.write_saf", bug)
    with pytest.raises(ValueError, match="bug"):
        await run_export()
