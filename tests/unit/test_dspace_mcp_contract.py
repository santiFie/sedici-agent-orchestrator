"""
Contrato del MCP de DSpace (spec 020, FR-010): sus tools no cambian al usar el cliente compartido.

- Los nombres y parámetros se comparan con `tests/fixtures/dspace_mcp_tools.json`, generado antes de la
  migración, en un proceso aparte con el `PYTHONPATH` de la imagen.
- Las respuestas se prueban con las tools reales contra el DSpace simulado de `clients/dspace_server.py`.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest
import requests

import packages.clients.dspace_import as importer_module
from tests.unit.clients.dspace_server import MAPFILE, FakeDSpaceServer

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "mcps" / "dspace_mcp" / "src"
FIXTURES = ROOT / "tests" / "fixtures"

_MODULES = ("search", "communities", "collections", "items", "epersons", "export", "workflow", "import_tools")


class _ToolRegistry:
    """Reemplaza a `FastMCP`: guarda las funciones que registran las tools."""

    def __init__(self) -> None:
        self.tools: dict[str, Callable[..., Any]] = {}

    def tool(self):
        def register(function):
            self.tools[function.__name__] = function
            return function
        return register


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(importer_module, "time", _FakeClock())
    return FakeDSpaceServer()


@pytest.fixture
def tools(server):
    registry, client = _ToolRegistry(), server.client()
    for name in _MODULES:
        importlib.import_module(f"mcps.dspace_mcp.src.tools.{name}").register(registry, client)
    return registry.tools


@pytest.fixture
def saf(tmp_path):
    item = tmp_path / "saf" / "item_000"
    item.mkdir(parents=True)
    (item / "dublin_core.xml").write_text("<dublin_core/>")
    return str(tmp_path / "saf")


def test_tools_keep_their_names_and_parameters():
    result = subprocess.run(
        [sys.executable, str(FIXTURES / "dump_mcp_tools.py")],
        cwd=SRC, env={**os.environ, "PYTHONPATH": f"{ROOT}:{SRC}"}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    expected = json.loads((FIXTURES / "dspace_mcp_tools.json").read_text(encoding="utf-8"))
    assert json.loads(result.stdout) == expected


# ─── Texto de los errores ─────────────────────────────────────────────────────


def test_http_error_keeps_the_status_and_the_body(tools, server):
    server.script["process"] = [(503, "mantenimiento")]
    assert tools["get_process_status"]("7") == {"error": "DSpace API error: 503 — mantenimiento"}


def test_connection_failure_is_an_error_instead_of_an_exception(tools, server):
    server.script["process"] = [requests.ConnectionError("connection refused")]
    result = tools["get_process_status"]("7")
    assert set(result) == {"error"}
    assert result["error"].startswith("DSpace API error: ") and "None" not in result["error"]


def test_failure_before_an_update_keeps_the_short_text(tools, server):
    server.script["collection"] = [(404, "no existe")]
    result = tools["update_collection"]("abc")
    assert result == {"error": "Could not fetch current collection: 404"}


def test_every_tool_catches_the_client_errors():
    """Ninguna tool quedó atrapando las excepciones de `requests`, que el cliente ya no lanza."""
    for path in SRC.rglob("*.py"):
        assert not re.search(r"\brequests\b|exc\.response|dspace_client", path.read_text(encoding="utf-8")), path.name


# ─── Importación ──────────────────────────────────────────────────────────────


def test_completed_import_keeps_its_keys(tools, server, saf):
    result = tools["import_saf_from_directory"](saf, "123456789/5", send_through_workflow=True)
    assert set(result) == {
        "process_id", "status", "action", "collection", "mapfile", "log_excerpt", "validated_only", "files_found",
    }
    assert (result["process_id"], result["status"], result["mapfile"]) == (42, "COMPLETED", MAPFILE)
    assert result["log_excerpt"].endswith("línea 30")
    (launch,) = server.launches
    assert b'"-w"' in launch and b"123456789/5" in launch


def test_failed_import_keeps_its_keys(tools, server, saf):
    server.process_status = "FAILED"
    result = tools["import_saf_from_directory"](saf, "123456789/5")
    assert (result["error"], result["process_id"], result["status"]) == ("Import process 42 failed.", 42, "FAILED")
    assert set(result) == {"error", "process_id", "status", "log_excerpt"}


def test_import_that_does_not_finish_in_time(tools, server, saf):
    server.process_status = "RUNNING"
    assert tools["import_saf_from_directory"](saf, "123456789/5", timeout_seconds=30) == {
        "error": "Import timed out after 30s. Process 42 is still RUNNING. Use get_process_status() to check later.",
        "process_id": "42",
        "status": "RUNNING",
    }


def test_rejected_import_reports_the_status(tools, server, saf):
    server.script["launch"] = [(422, "zip inválido")]
    assert tools["import_saf_from_directory"](saf, "123456789/5") == {
        "error": "Failed to start import process: 422 — zip inválido",
    }


def test_import_leaves_no_launch_record(tools, saf, tmp_path):
    """El registro de envío es del pipeline: la tool importa lo que le piden, también dos veces."""
    tools["import_saf_from_directory"](saf, "123456789/5")
    assert tools["import_saf_from_directory"](saf, "123456789/5")["status"] == "COMPLETED"
    assert not list(tmp_path.rglob("import_launch_*"))


# ─── Exportación ──────────────────────────────────────────────────────────────


def test_export_downloads_the_csv(tools, server, tmp_path):
    server.script["files"] = [(200, {"_embedded": {"files": [{
        "name": "coleccion.csv",
        "_links": {"content": {"href": "http://publico/server/api/core/bitstreams/csv/content"}},
    }]}})]
    server.script["other"] = [(200, "id,title\n1,Uno\n")]
    result = tools["export_collection_csv"]("abc", download_directory=str(tmp_path))
    assert result == {
        "process_id": "42", "status": "COMPLETED", "collection_uuid": "abc", "line_count": 2,
        "csv_path": str(tmp_path / "collection_abc.csv"),
    }
    assert (tmp_path / "collection_abc.csv").read_text() == "id,title\n1,Uno\n"


def test_export_that_does_not_finish_in_time(tools, server, tmp_path):
    server.process_status = "RUNNING"
    result = tools["export_collection_csv"]("abc", download_directory=str(tmp_path), timeout_seconds=10)
    assert result == {
        "error": "Export timed out after 10s. Process 42 is still RUNNING. Use get_process_status() to check later.",
        "process_id": "42",
        "status": "RUNNING",
    }


# ─── Espera del proceso, en las dos tools ─────────────────────────────────────


@pytest.fixture(params=["import", "export"])
def launch(request, tools, saf, tmp_path):
    """Lanza un proceso con cada tool y espera hasta 30 s."""
    if request.param == "import":
        return lambda: tools["import_saf_from_directory"](saf, "123456789/5", timeout_seconds=30)
    return lambda: tools["export_collection_csv"]("abc", download_directory=str(tmp_path), timeout_seconds=30)


@pytest.mark.parametrize(
    ("outcome", "cause"),
    [((503, "mantenimiento"), "503 — mantenimiento"), (requests.ConnectionError("refused"), "No se pudo conectar")],
    ids=["503", "network"],
)
def test_outage_while_waiting_is_not_reported_as_running(launch, server, outcome, cause):
    """El LLM que usa la tool toma `status` como un hecho: no puede ser un estado que nadie consultó."""
    server.script["process"] = [outcome] * 200
    result = launch()
    assert cause in result["error"] and "still RUNNING" not in result["error"]
    assert (result["process_id"], result["status"]) == ("42", "UNKNOWN")


def test_missing_process_while_waiting_keeps_the_error_format(launch, server):
    server.script["process"] = [(404, "no existe")]
    assert launch() == {"error": "Failed to poll process status: 404 — no existe"}
