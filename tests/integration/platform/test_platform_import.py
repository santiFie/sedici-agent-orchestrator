"""
Importación de punta a punta por la plataforma: reemplaza la corrida manual del flujo.

Hace lo mismo que un operador desde la web:
  1. lanza una importación por `POST /api/imports` con un CSV de origen y el export de SEDICI;
  2. el `worker-pipeline` corre el grafo real (agente LLM del crosswalk de la fuente, crosswalk,
     deduplicación, SAF, validación del destino y dry-run contra DSpace);
  3. resuelve los HITL por la bandeja (`/api/approvals`), como lo haría el operador.

**Nunca importa en DSpace:** la aprobación de la importación definitiva (`approve_import`) se
rechaza siempre. Los HITL se resuelven con una lista cerrada de respuestas (`_ANSWERS`); uno que no
está en la lista cancela el run y hace fallar el test con su contenido a la vista.

Requiere los servicios (`make up`: DSpace, backend de Crosswalk/Deduplicador) y la plataforma
(`make platform-up` y `make platform-create-admin-dev`). Usa un LLM real (el config de crosswalk de
la fuente no está en disco, como en la corrida manual): consume tokens. Se corre con `make test-flow`.
"""

from __future__ import annotations

import socket
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "tests" / "data" / "crosswalk_dedup"
SOURCE_CSV = DATA / "source_inputs" / "springer_sample.csv"
REPOSITORY_CSV = DATA / "repository" / "sedici_sample.csv"
# Colección de prueba del DSpace local (la misma que usan los tests del servidor de LangGraph)
TARGET_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"

RUN_TIMEOUT = 900          # segundos: el agente LLM y el dry-run de DSpace pueden tardar
POLL_INTERVAL = 3
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}

# Única respuesta permitida para cada HITL. `approve_import` se rechaza SIEMPRE: el test nunca
# llega a `ImportToDspace`.
_ANSWERS: dict[str, str] = {
    "validate_regex": "accept",     # el separador que propone el agente, como haría el operador
    "approve_import": "reject",
}
# Nodos que el flujo tiene que recorrer (eventos `progress` del run)
_EXPECTED_NODES = (
    "GenerateSourceCrosswalkConfig", "MapSourceToGeneric", "Deduplicate",
    "MapToSediciFormat", "GenerateSafToImport", "DryRunImport",
)


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def _events(run: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [event["payload"] for event in run["events"] if event["type"] == kind]


def _diagnostic(run: dict[str, Any]) -> str:
    """Resumen del run para el mensaje de un assert: estado, error y los últimos avisos."""
    logs = [f"{e.get('level', '')} {e.get('logger', '')}: {e.get('message', '')}" for e in _events(run, "log")]
    errors = [e.get("message", "") for e in _events(run, "error")]
    return (
        f"status={run['status']} error={run.get('error')!r}\n"
        f"errores: {errors[-5:]}\n" + "\n".join(logs[-15:])
    )


def _resolve(admin: httpx.Client, run_id: str, seen: dict[str, dict[str, Any]]) -> None:
    """Responde los HITL pendientes del run con `_ANSWERS`; cancela el run ante uno inesperado."""
    pending = [a for a in admin.get("/api/approvals").json() if a["run_id"] == run_id]
    for approval in pending:
        detail = admin.get(f"/api/approvals/{approval['id']}").json()
        kind = detail["kind"]
        option = _ANSWERS.get(kind)
        options = [o["id"] for o in detail["payload"].get("options", [])]
        if option is None or option not in options:
            admin.post(f"/api/runs/{run_id}/cancel")
            pytest.fail(
                f"HITL inesperado en {detail['node']} ({kind}, opciones {options}): se canceló el run.\n"
                f"{detail['payload'].get('title')}: {detail['payload'].get('summary')}"
            )
        # Salvaguarda explícita: aprobar la importación definitiva escribiría en DSpace
        assert not (kind == "approve_import" and option != "reject"), "el test nunca aprueba la importación"
        seen[kind] = detail
        response = admin.post(f"/api/approvals/{approval['id']}/resolve", json={"option_id": option})
        assert response.status_code == 202, response.text


@pytest.mark.skipif(not _reachable("localhost", 8000), reason="El backend de Crosswalk/Deduplicador no está levantado")
@pytest.mark.skipif(not _reachable("localhost", 8080), reason="DSpace no está levantado")
def test_csv_import_runs_until_the_dry_run_and_is_rejected(admin: httpx.Client):
    """
    Qué verifica: una importación desde un CSV corre en la plataforma hasta el dry-run real en
    DSpace, pide la aprobación y, al rechazarla, termina cancelada sin pasar por `ImportToDspace`.
    Por qué importa: es la corrida manual de cada spec (SC-004 de la 018), sin escribir en DSpace.
    """
    with SOURCE_CSV.open("rb") as source, REPOSITORY_CSV.open("rb") as repository:
        response = admin.post(
            "/api/imports",
            data={
                "source_name": "springer",
                "dspace_collection": TARGET_COLLECTION,
                "input_source_type": "csv",
                "enrichment_enabled": "false",
            },
            files={
                "source_csv": (SOURCE_CSV.name, source, "text/csv"),
                "repository_csv": (REPOSITORY_CSV.name, repository, "text/csv"),
            },
        )
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]

    seen: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + RUN_TIMEOUT
    while True:
        run = admin.get(f"/api/runs/{run_id}").json()
        if run["status"] in TERMINAL:
            break
        if run["status"] == "waiting_approval":
            _resolve(admin, run_id, seen)
        if time.monotonic() > deadline:
            admin.post(f"/api/runs/{run_id}/cancel")
            pytest.fail(f"El run {run_id} no terminó en {RUN_TIMEOUT} s: se canceló.\n{_diagnostic(run)}")
        time.sleep(POLL_INTERVAL)

    # Llegó a la aprobación con el dry-run hecho, y se rechazó
    assert "approve_import" in seen, f"El run terminó sin pedir la aprobación.\n{_diagnostic(run)}"
    evidence = {
        key: value
        for block in seen["approve_import"]["payload"].get("evidence", [])
        for key, value in (block.get("items") or {}).items()
    }
    assert evidence.get("Proceso del dry-run"), evidence
    assert evidence.get("Ítems a importar"), evidence

    assert run["status"] == "cancelled", _diagnostic(run)
    assert "rechazó la importación" in (run.get("error") or ""), _diagnostic(run)

    nodes = {event.get("node") for event in _events(run, "progress")}
    assert "ImportToDspace" not in nodes
    missing = [node for node in _EXPECTED_NODES if node not in nodes]
    assert not missing, f"Nodos sin ejecutar: {missing}\n{_diagnostic(run)}"
    # Ningún nodo terminó con un error abierto (un error recuperado no deja `node_error`)
    node_errors = [e for e in _events(run, "progress") if e.get("node_error")]
    assert not node_errors, node_errors
