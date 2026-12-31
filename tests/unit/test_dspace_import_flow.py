"""
Tests unitarios del flujo de importación a DSpace (hallazgo H2).

H2: ImportToDspace fallaba en silencio (seis `return {}` sin registrar el error)
y el pipeline terminaba como si hubiera importado. El flujo nuevo es:

  ValidateDspaceTarget ⇄ ErrorReview[ValidateDspaceTarget] (HITL) → DryRunImport
    → ApproveImport (HITL) → ImportToDspace

Desde H4 los errores del destino son `ErrorContract` (D5) y cada nodo tiene su
`ErrorReview`; las dos revisiones vuelven a ValidateDspaceTarget (D21).

Los tests compilan el ExportSubgraph real con un checkpointer en memoria y
reemplazan los nodos previos al SAF por stubs. DSpace se simula a nivel de la sesión HTTP
(`tests/unit/clients/dspace_server.py`), así que corren el cliente y el importador reales; las
credenciales se leen de un .env temporal con la función real.
No requieren Docker ni LLM.
"""

import dataclasses
import time
from typing import Optional

import pytest
import pytest_asyncio
import requests
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, TimeoutPolicy

import packages.bulk_import.clients.dspace as factory_module
import packages.bulk_import.errors.profiles as profiles_module
import packages.bulk_import.nodes.import_node as import_node_module
import packages.bulk_import.subgraphs.export as export_module
import packages.clients.dspace_import as importer_module
from packages.bulk_import.nodes.import_node import import_to_dspace
from packages.clients.dspace import DSpaceClient
from packages.clients.errors import ServiceNotConfigured
from tests.unit.clients.dspace_server import PASSWORD, FakeDSpaceServer, ProcessDied


VALID_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"
OTHER_COLLECTION = "0f6c7b1e-2a3d-4c5e-8f9a-1b2c3d4e5f60"

_RUNNING = (200, {"processStatus": "RUNNING"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_env(path, password: str) -> None:
    path.write_text(
        "DSPACE_BASE_URL=http://dspace.test/server\n"
        "DSPACE_EMAIL=admin@test\n"
        f"DSPACE_PASSWORD={password}\n"
    )


class _FakeClock:
    """Reloj del importador: esperar a un proceso no duerme de verdad."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """.env temporal con credenciales válidas, leído por la fábrica `dspace_client`."""
    path = tmp_path / ".env"
    _write_env(path, PASSWORD)
    monkeypatch.setattr(factory_module, "_ENV_PATH", str(path))
    return path


@pytest.fixture
def dspace(monkeypatch, env_file):
    """DSpace simulado. Todo cliente que crea el pipeline queda conectado a él."""
    server = FakeDSpaceServer()
    server.collections = {VALID_COLLECTION, OTHER_COLLECTION}

    def connected_client(*args):
        client = DSpaceClient(*args)
        client.session.mount("http://", server)
        return client

    monkeypatch.setattr(factory_module, "DSpaceClient", connected_client)
    monkeypatch.setattr(importer_module, "time", _FakeClock())
    return server


@pytest.fixture
def base_state(tmp_path):
    saf_dir = tmp_path / "saf"
    saf_dir.mkdir()
    return {
        "dspace_collection": VALID_COLLECTION,
        "saf_output_path": str(saf_dir),
        "import_mapfile_path": str(tmp_path / "mapfile.txt"),
        "node_errors": {},
    }


async def _noop_node(state: dict) -> dict:
    """Stub async: `MapToSediciFormat` tiene `TimeoutPolicy`, que LangGraph solo acepta en nodos async."""
    return {}


@pytest_asyncio.fixture
async def export_flow(monkeypatch, dspace):
    """
    ExportSubgraph real con checkpointer y los nodos previos al SAF como stubs.
    Devuelve `run(input)`, que invoca o reanuda el mismo thread.
    """
    for name in (
        "generate_sedici_target_crosswalk_config",
        "map_to_sedici_format",
        "metadata_corrections",
        "generate_saf_to_import",
    ):
        monkeypatch.setattr(export_module, name, _noop_node)

    graph = await export_module.build_export_subgraph(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "test-dspace-import"}}

    async def run(graph_input):
        return await graph.ainvoke(graph_input, config)

    return run


def _interrupt(result) -> Optional[dict]:
    """Payload del interrupt pendiente, o None si el subgrafo terminó."""
    interrupts = result.get("__interrupt__")
    return interrupts[0].value if interrupts else None


def _error_code(payload: dict) -> str:
    """Code del error que el ErrorReview muestra en su evidencia."""
    return payload["evidence"][0]["items"]["Code"]


# ---------------------------------------------------------------------------
# Camino feliz y punto de no retorno
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_import_runs_once_after_dry_run_and_approval(export_flow, dspace, base_state):
    """
    Validación OK → dry-run → pausa para aprobar → aprobación → una sola importación
    definitiva (sin `-v`) y sin finalización.
    """
    result = await export_flow(base_state)

    assert _interrupt(result)["kind"] == "approve_import"
    assert dspace.dry_runs == [True]

    result = await export_flow(Command(resume={"option_id": "approve"}))

    assert _interrupt(result) is None
    assert dspace.dry_runs == [True, False]
    assert "termination" not in result


@pytest.fixture
def short_import_timeout(monkeypatch):
    """`TimeoutPolicy` corto para ImportToDspace. Se pide antes que `export_flow`, que compila el grafo."""
    profile = profiles_module.get_profile("ImportToDspace")
    monkeypatch.setitem(
        profiles_module._PROFILES, "ImportToDspace",
        dataclasses.replace(profile, timeout=TimeoutPolicy(run_timeout=1.0)),
    )


@pytest.mark.asyncio
async def test_import_timeout_is_outcome_unknown_and_never_retried(short_import_timeout, export_flow, dspace, base_state):
    """
    Vence el `TimeoutPolicy` del pivot mientras el hilo sigue esperando a DSpace:
    se informa `IMPORT_OUTCOME_UNKNOWN` (DSpace pudo haber importado) y no se reintenta.
    """
    dspace.script["launch"] = [None, lambda: time.sleep(2.0)]
    await export_flow(base_state)

    result = await export_flow(Command(resume={"option_id": "approve"}))

    assert result["termination"]["kind"] == "fatal"
    assert result["termination"]["code"] == "IMPORT_OUTCOME_UNKNOWN"
    assert result["termination"]["node"] == "ImportToDspace"
    assert dspace.dry_runs == [True, False]  # una sola importación definitiva


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("collection", "resume", "expected_runs"),
    [
        (VALID_COLLECTION, {"option_id": "reject"}, [True]),   # rechazo tras el dry-run
        ("123456789/5", {"option_id": "abort"}, []),          # abort en el review del destino
    ],
    ids=["reject_at_approval", "abort_at_target_review"],
)
async def test_human_abort_never_reaches_import(export_flow, dspace, base_state, collection, resume, expected_runs):
    """Ninguna salida del operador distinta de "approve" llega a la importación definitiva."""
    await export_flow({**base_state, "dspace_collection": collection})
    result = await export_flow(Command(resume=resume))

    assert _interrupt(result) is None
    assert dspace.dry_runs == expected_runs
    assert result["termination"]["kind"] == "human_abort"


# ---------------------------------------------------------------------------
# Credenciales y colección
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rejected_credentials_are_fatal(export_flow, dspace, base_state, env_file):
    """D7 de H6: credenciales rechazadas terminan la importación, sin pausar ni llegar al dry-run."""
    _write_env(env_file, "incorrecta")

    result = await export_flow(base_state)

    assert _interrupt(result) is None
    assert (result["termination"]["kind"], result["termination"]["code"]) == ("fatal", "DSPACE_AUTH_REJECTED")
    assert dspace.dry_runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_collection", "expected_error"),
    [
        ("123456789/5", "DSPACE_COLLECTION_INVALID"),                   # handle: solo se aceptan UUID
        ("11111111-2222-3333-4444-555555555555", "DSPACE_COLLECTION_NOT_FOUND"),
    ],
)
async def test_operator_provides_new_collection(export_flow, dspace, base_state, initial_collection, expected_error):
    """Colección inválida o inexistente → pausa → el operador da otro UUID y ese es el que se valida e importa."""
    result = await export_flow({**base_state, "dspace_collection": initial_collection})
    assert _error_code(_interrupt(result)) == expected_error

    result = await export_flow(Command(resume={"option_id": "change_collection", "values": {"collection": OTHER_COLLECTION}}))

    assert _interrupt(result)["kind"] == "approve_import"
    assert result["dspace_collection"] == OTHER_COLLECTION
    assert dspace.fetched_collections[-1] == OTHER_COLLECTION
    assert OTHER_COLLECTION.encode() in dspace.launches[-1]


@pytest.mark.asyncio
async def test_collection_with_surrounding_spaces_is_accepted(export_flow, dspace, base_state):
    """La validación recorta el UUID; el dry-run y la importación tienen que aceptar el mismo valor."""
    result = await export_flow({**base_state, "dspace_collection": f" {VALID_COLLECTION} "})
    assert _interrupt(result)["kind"] == "approve_import"

    result = await export_flow(Command(resume={"option_id": "approve"}))

    assert "termination" not in result or result["termination"] is None
    assert dspace.dry_runs == [True, False]


@pytest.mark.asyncio
async def test_invalid_review_response_asks_again(export_flow, dspace, base_state):
    """Una respuesta inválida en el review vuelve a preguntar (con feedback) en lugar de romper el grafo (H8)."""
    await export_flow({**base_state, "dspace_collection": "no-es-uuid"})

    result = await export_flow(Command(resume={"option_id": "change_collection"}))  # falta el UUID
    payload = _interrupt(result)

    assert payload["kind"] == "error_review"
    assert "feedback" in payload
    assert dspace.dry_runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_dry_run_auth_error_is_fatal(export_flow, dspace, base_state, status):
    # Con la sesión recién abierta, un 401 repetido es un rechazo de permisos
    dspace.script["launch"] = [status, status]

    result = await export_flow(base_state)

    assert _interrupt(result) is None
    assert result["termination"]["code"] == "DSPACE_AUTH_REJECTED"
    assert result["termination"]["node"] == "DryRunImport"


# ---------------------------------------------------------------------------
# DSpace caído: reintentos automáticos y revisión
# ---------------------------------------------------------------------------

@pytest.fixture
def fast_retry(monkeypatch):
    """Reintentos sin espera. Se pide antes que `export_flow`, que compila el grafo."""
    policy = profiles_module.RETRY_POLICIES[profiles_module.NodeKind.EXTERNAL]._replace(initial_interval=0.001, jitter=False)
    monkeypatch.setattr(profiles_module, "RETRY_POLICIES", {
        **profiles_module.RETRY_POLICIES, profiles_module.NodeKind.EXTERNAL: policy,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "outcome", "node", "attempts"),
    [
        ("collection", 503, "ValidateDspaceTarget", 3),
        ("collection", requests.ConnectionError("connection refused"), "ValidateDspaceTarget", 3),
        ("collection", 500, "ValidateDspaceTarget", 1),
        # Desde la spec 020: antes contaban como un rechazo de la colección o del dry-run
        ("collection", 408, "ValidateDspaceTarget", 3),
        ("collection", 429, "ValidateDspaceTarget", 3),
        ("collection", 405, "ValidateDspaceTarget", 1),
        # La URL no es la de la API: antes, "la colección no existe" o una excepción sin tratar
        ("status", 404, "ValidateDspaceTarget", 1),
        ("login", (200, ""), "ValidateDspaceTarget", 1),
        ("launch", 500, "DryRunImport", 1),
        ("launch", 429, "DryRunImport", 3),
    ],
)
async def test_dspace_unavailable_goes_to_review_and_revalidates(
    fast_retry, export_flow, dspace, base_state, step, outcome, node, attempts,
):
    """D12 de H6: DSpace caído pausa en la revisión del nodo; "retry_later" revalida el destino y sigue."""
    dspace.script[step] = [outcome] * attempts  # lo transitorio agota la RetryPolicy del nodo

    payload = _interrupt(await export_flow(base_state))

    assert payload["node"] == f"ErrorReview[{node}]"
    assert _error_code(payload) == "DSPACE_UNAVAILABLE"
    assert [o["id"] for o in payload["options"]] == ["retry_later", "abort"]
    assert dspace.script[step] == []

    fetched_before = len(dspace.fetched_collections)
    result = await export_flow(Command(resume={"option_id": "retry_later"}))

    assert len(dspace.fetched_collections) == fetched_before + 1  # pasó otra vez por ValidateDspaceTarget
    assert _interrupt(result)["kind"] == "approve_import"
    assert False not in dspace.dry_runs


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [requests.ConnectionError("connection refused"), 503, 500], ids=["network", "503", "500"])
async def test_dspace_down_while_waiting_for_the_dry_run_goes_to_review(fast_retry, export_flow, dspace, base_state, outcome):
    """
    Qué verifica: si DSpace cae con el dry-run ya lanzado y no vuelve dentro del plazo, el run se pausa.
    Por qué importa: repetir el dry-run no tiene efectos; un fatal obliga a relanzar todo el pipeline.
    """
    dspace.script["process"] = [_RUNNING] + [outcome] * 1000

    payload = _interrupt(await export_flow(base_state))

    assert payload["node"] == "ErrorReview[DryRunImport]"
    assert _error_code(payload) == "DSPACE_UNAVAILABLE"
    assert [o["id"] for o in payload["options"]] == ["retry_later", "abort"]

    dspace.script["process"] = []
    result = await export_flow(Command(resume={"option_id": "retry_later"}))
    assert _interrupt(result)["kind"] == "approve_import"
    assert False not in dspace.dry_runs


@pytest.mark.asyncio
async def test_credentials_rejected_while_waiting_for_the_dry_run_are_fatal(export_flow, dspace, base_state):
    """La sesión vence durante la espera y DSpace rechaza el login nuevo: el code dice la causa real."""
    dspace.script["process"] = [401]
    dspace.script["login"] = [None, None, 401]  # validación, dry-run y renovación

    result = await export_flow(base_state)

    assert result["termination"]["code"] == "DSPACE_AUTH_REJECTED"
    assert result["termination"]["node"] == "DryRunImport"


@pytest.mark.asyncio
async def test_approval_shows_the_columns_that_are_not_imported(export_flow, dspace, base_state):
    """D20 de H6: lo que no se mapeó no detiene el flujo, pero el operador lo ve antes de aprobar."""
    payload = _interrupt(await export_flow({**base_state, "sedici_omitted_columns": ["notas", "interno"]}))

    (block,) = [b for b in payload["evidence"] if "NO se importan" in b["title"]]
    assert "notas, interno" in block["text"]


def _write_rows(path, count: int, header: str = "id,title") -> str:
    """CSV con `count` filas de datos; una de ellas con un salto de línea dentro de un campo."""
    rows = [f'{i},"Título {i}"' for i in range(count)]
    if rows:
        rows[0] = '0,"Título con\nsalto de línea"'
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_approval_shows_the_batch_summary(export_flow, dspace, base_state, tmp_path):
    """Ítem 16: antes de la acción pivot, el operador ve por dónde pasó cada fila del lote."""
    state = {
        **base_state,
        "input_source_type": "pdf_minio",
        "source_csv_path": _write_rows(tmp_path / "source_from_pdfs.csv", 10),
        "pdf_quarantine_path": _write_rows(tmp_path / "pdf_quarantine.csv", 2),
        "pending_to_review_csv_path": _write_rows(tmp_path / "pending_to_review.csv", 1),
        "dedup_source_csv_path": _write_rows(tmp_path / "dedup_source.csv", 9),
        "reconciled_csv_path": _write_rows(tmp_path / "reconciled.csv", 6),
        "enrichment_enabled": True,
        "enrichment_stats": {"total": 10, "enriched": 4, "errors": 1},
        "suggestion_stats": {"searched": 3, "matched": 1, "ambiguous": 2},
    }

    payload = _interrupt(await export_flow(state))

    blocks = {block["title"]: block for block in payload["evidence"]}
    assert blocks["Resumen del lote"]["items"] == {
        "Filas de la fuente": 10,
        "PDFs que no se pudieron extraer": 2,
        "Filas apartadas para revisión manual": 1,
        "Filas enviadas al Deduplicador": 9,
        "Descartadas como duplicadas": 3,
        "Filas que quedan para importar": 6,
    }
    assert blocks["Enriquecimiento"]["items"] == {
        "Filas del lote": 10, "Encontradas en los catálogos": 4, "No se pudieron consultar": 1,
    }
    assert blocks["Sugerencias para la revisión manual"]["items"] == {
        "Filas buscadas por título": 3, "Con una obra que coincide": 1, "Con obras parecidas": 2,
    }


def test_batch_summary_omits_the_stages_that_did_not_run(tmp_path):
    """Un lote CSV sin enriquecimiento ni cuarentena: no aparecen PDFs ni enriquecimiento."""
    summary = import_node_module.build_batch_summary({
        "input_source_type": "csv",
        "source_csv_path": _write_rows(tmp_path / "source.csv", 3),
        "enrichment_stats": {"errors": 0},
        "suggestion_stats": {"searched": 1},
    })

    assert (summary.source_rows, summary.pdf_quarantined, summary.pending_review) == (3, None, 0)
    assert (summary.sent_to_dedup, summary.duplicates_discarded, summary.enrichment) == (None, None, {})
    assert summary.suggestions == {}
    (block,) = import_node_module._batch_summary_blocks(summary)
    assert block.items == {"Filas de la fuente": 3, "Filas apartadas para revisión manual": 0}


# ---------------------------------------------------------------------------
# Fatales directos (sin HITL)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "detail"),
    [
        ({"process": [(200, {"processStatus": "FAILED"})], "log": [(200, "ERROR: metadata inválida en item_003")]}, "item_003"),
        ({"process": [_RUNNING] * 200}, "proceso 42"),
        ({"launch": [422]}, "422"),
        ({"launch": [(202, "")]}, "id del proceso"),
    ],
    ids=["process_failed", "poll_timeout", "launch_rejected", "missing_process_id"],
)
async def test_failed_dry_run_is_fatal_without_approval(export_flow, dspace, base_state, script, detail):
    """Un dry-run fallido o sin resultado termina en fatal DRY_RUN_FAILED con el detalle, sin pedir la aprobación."""
    dspace.script.update(script)

    result = await export_flow(base_state)

    assert _interrupt(result) is None
    assert result["termination"]["code"] == "DRY_RUN_FAILED"
    assert detail in result["termination"]["message"]
    assert dspace.dry_runs == [True]


# ---------------------------------------------------------------------------
# ImportToDspace ya no falla en silencio (regresión de H2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("script", "expected_code", "process_id"),
    [
        ({"process": [(200, {"processStatus": "FAILED"})]}, "IMPORT_FAILED", "42"),
        ({"login": [401]}, "IMPORT_FAILED", None),
        ({"login": [(200, "")]}, "IMPORT_FAILED", None),
        ({"launch": [422]}, "IMPORT_FAILED", None),
        ({"process": [_RUNNING] * 200}, "IMPORT_OUTCOME_UNKNOWN", "42"),
        ({"process": [403]}, "IMPORT_OUTCOME_UNKNOWN", "42"),
        ({"launch": [(202, "")]}, "IMPORT_OUTCOME_UNKNOWN", None),
        ({"launch": [502]}, "IMPORT_OUTCOME_UNKNOWN", None),
        ({"launch": [429]}, "IMPORT_OUTCOME_UNKNOWN", None),
    ],
    ids=["process_failed", "login_rejected", "login_without_token", "launch_rejected",
         "poll_timeout", "poll_forbidden", "missing_process_id", "launch_502", "launch_429"],
)
@pytest.mark.asyncio
async def test_real_import_failure_leaves_fatal_termination(dspace, base_state, script, expected_code, process_id):
    """Cada resultado distinto de COMPLETED deja una finalización fatal, con el id del proceso si se conoce."""
    dspace.script.update(script)

    result = await import_to_dspace(base_state)

    assert result["termination"]["kind"] == "fatal"
    assert result["termination"]["code"] == expected_code
    assert result["termination"]["cause"].context.get("process_id") == process_id


@pytest.mark.asyncio
async def test_completed_import_writes_the_mapfile(dspace, base_state, tmp_path):
    assert await import_to_dspace(base_state) == {}
    assert "item_000" in (tmp_path / "mapfile.txt").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(("state_value", "expected"), [(None, True), (False, False)], ids=["default", "explicit_false"])
async def test_exclude_bitstreams_defaults_to_true_but_respects_false(dspace, base_state, state_value, expected):
    """Regresión: `state.get(...) or True` ignoraba un False explícito."""
    state = dict(base_state)
    if state_value is not None:
        state["import_exclude_bitstreams"] = state_value

    await import_to_dspace(state)

    assert (b'"-x"' in dspace.launches[-1]) is expected


@pytest.mark.parametrize("missing", ["DSPACE_BASE_URL", "DSPACE_EMAIL", "DSPACE_PASSWORD"])
def test_missing_dspace_setting_is_reported_without_connecting(dspace, env_file, monkeypatch, missing):
    """Sin URL por defecto (D10): si falta cualquiera de las tres variables, no se intenta conectar."""
    lines = env_file.read_text().splitlines(keepends=True)
    env_file.write_text("".join(line for line in lines if not line.startswith(missing)))
    monkeypatch.delenv(missing, raising=False)

    with pytest.raises(ServiceNotConfigured, match=missing):
        factory_module.dspace_client().login()
    assert dspace.calls == []


def test_dspace_url_is_used_as_is(env_file):
    """La URL no se reescribe: host.docker.internal solo sirve dentro de un contenedor y localhost solo en el host."""
    env_file.write_text("DSPACE_BASE_URL=http://host.docker.internal:8080/server/\n")

    assert factory_module.dspace_client().base_url == "http://host.docker.internal:8080/server"


# ---------------------------------------------------------------------------
# H7: la importación definitiva no se lanza dos veces
# (todos los puntos de corte están en tests/unit/clients/test_dspace_import.py)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "second_code"),
    [
        ({}, None),
        ({"process": [(200, {"processStatus": "FAILED"})] * 2}, "IMPORT_FAILED"),
        ({"process": [_RUNNING] * 105}, None),  # venció la espera y después el proceso terminó bien
        ({"launch": [502]}, "IMPORT_OUTCOME_UNKNOWN"),
    ],
    ids=["completed", "failed", "timeout_then_completed", "lost_response"],
)
async def test_import_is_never_launched_twice(dspace, base_state, script, second_code):
    """
    Qué verifica: si el nodo se repite (caída antes del checkpoint, «Retomar»), no vuelve a lanzar la
    importación. Con el id del proceso informa el resultado real (spec 020); sin él, que no se sabe.
    Por qué importa: duplicaría ítems en el repositorio, y eso no se puede deshacer de forma automática.
    """
    dspace.script.update(script)
    await import_to_dspace(base_state)

    result = await import_to_dspace(base_state)

    assert dspace.dry_runs == [False]
    assert result.get("termination", {}).get("code") == second_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "expected_code"),
    [("process", None), ("launch", "IMPORT_OUTCOME_UNKNOWN")],
    ids=["process_id_known", "process_id_lost"],
)
async def test_resuming_an_interrupted_import_does_not_send_it_again(export_flow, dspace, base_state, step, expected_code):
    """
    Qué verifica: el nodo se corta con el lote ya enviado y se retoma desde el checkpoint, como hace «Retomar».
    Por qué importa: la plataforma permite retomar un run cortado en ImportToDspace (spec 020, D8) y
    una segunda importación duplicaría ítems.
    """
    await export_flow(base_state)
    dspace.script[step] = [ProcessDied()]
    with pytest.raises(ProcessDied):
        await export_flow(Command(resume={"option_id": "approve"}))

    result = await export_flow(None)

    assert dspace.dry_runs == [True, False]
    assert (result.get("termination") or {}).get("code") == expected_code


@pytest.mark.asyncio
async def test_launch_record_lives_in_the_workspace(dspace, base_state, tmp_path):
    """Con `workspace_dir`, ahí; si no, junto al SAF. En la plataforma es `work/`, que sobrevive a una falla."""
    work = tmp_path / "work"
    work.mkdir()
    await import_to_dspace({**base_state, "workspace_dir": str(work)})
    assert len(list(work.glob("import_launch_*.json"))) == 1

    await import_to_dspace(base_state)
    assert len(list(tmp_path.glob("import_launch_*.json"))) == 1
