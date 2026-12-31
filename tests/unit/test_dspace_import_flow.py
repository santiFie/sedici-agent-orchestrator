"""
Tests unitarios del flujo de importación a DSpace (hallazgo H2).

H2: ImportToDspace fallaba en silencio (seis `return {}` sin registrar el error)
y el pipeline terminaba como si hubiera importado. El flujo nuevo es:

  ValidateDspaceTarget ⇄ ErrorReview[ValidateDspaceTarget] (HITL) → DryRunImport
    → ApproveImport (HITL) → ImportToDspace

Desde H4 los errores del destino son `ErrorContract` (D5) y cada nodo tiene su
`ErrorReview`; las dos revisiones vuelven a ValidateDspaceTarget (D21).

Los tests compilan el ExportSubgraph real con un checkpointer en memoria y
reemplazan los nodos previos al SAF por stubs. DSpace se sustituye por un fake
en la capa de I/O (connect_dspace, fetch_collection, run_import_process); las
credenciales se leen de un .env temporal con la función real.
No requieren Docker ni LLM.
"""

import dataclasses
import time
from dataclasses import dataclass, field
from typing import Optional

import pytest
import pytest_asyncio
import requests
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, TimeoutPolicy

import packages.bulk_import.clients.dspace_import_client as client_module
import packages.bulk_import.errors.profiles as profiles_module
import packages.bulk_import.nodes.dspace_target_node as target_node_module
import packages.bulk_import.nodes.import_node as import_node_module
import packages.bulk_import.subgraphs.export as export_module
from packages.bulk_import.clients.dspace_import_client import ImportRun
from packages.bulk_import.nodes.import_node import import_to_dspace


VALID_COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"
OTHER_COLLECTION = "0f6c7b1e-2a3d-4c5e-8f9a-1b2c3d4e5f60"
GOOD_PASSWORD = "secreto"

_COMPLETED = ImportRun("COMPLETED", "1", "Proceso completado", "item_000 10915/1\n")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} Error", response=response)


def _write_env(path, password: str) -> None:
    path.write_text(
        "DSPACE_BASE_URL=http://dspace.test/server\n"
        "DSPACE_EMAIL=admin@test\n"
        f"DSPACE_PASSWORD={password}\n"
    )


@dataclass
class FakeDSpace:
    """
    DSpace sustituto. `dry_run` y `real` son el resultado (ImportRun) o la
    excepción del proceso de importación; `fetch_error` reemplaza el GET de la colección.
    """
    collections: set = field(default_factory=lambda: {VALID_COLLECTION, OTHER_COLLECTION})
    fetch_error: Optional[Exception] = None
    dry_run: object = field(default_factory=lambda: _COMPLETED)
    real: object = field(default_factory=lambda: _COMPLETED)
    fetched: list = field(default_factory=list)
    runs: list = field(default_factory=list)  # validate_only de cada proceso lanzado
    configs: list = field(default_factory=list)
    real_delay: float = 0.0  # segundos que tarda la importación definitiva (bloquea el hilo)

    def connect(self, credentials):
        if credentials.password != GOOD_PASSWORD:
            raise PermissionError("Login failed (401).")
        return object()

    def fetch(self, _client, collection_uuid):
        self.fetched.append(collection_uuid)
        if self.fetch_error is not None:
            raise self.fetch_error
        if collection_uuid not in self.collections:
            raise _http_error(404)
        return {"uuid": collection_uuid}

    def run(self, _client, cfg):
        self.runs.append(cfg.validate_only)
        self.configs.append(cfg)
        outcome = self.dry_run if cfg.validate_only else self.real
        if not cfg.validate_only and self.real_delay:
            time.sleep(self.real_delay)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """.env temporal con credenciales válidas, leído por read_dspace_credentials."""
    path = tmp_path / ".env"
    _write_env(path, GOOD_PASSWORD)
    monkeypatch.setattr(client_module, "_ENV_PATH", str(path))
    return path


@pytest.fixture
def fake_dspace(monkeypatch, env_file):
    fake = FakeDSpace()
    for module in (target_node_module, import_node_module):
        monkeypatch.setattr(module, "connect_dspace", fake.connect)
    monkeypatch.setattr(target_node_module, "fetch_collection", fake.fetch)
    monkeypatch.setattr(import_node_module, "run_import_process", fake.run)
    return fake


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
async def export_flow(monkeypatch, fake_dspace):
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
async def test_import_runs_once_after_dry_run_and_approval(export_flow, fake_dspace, base_state):
    """
    Validación OK → dry-run → pausa para aprobar → aprobación → una sola importación
    definitiva (sin `-v`) y sin finalización.
    """
    result = await export_flow(base_state)

    assert _interrupt(result)["kind"] == "approve_import"
    assert fake_dspace.runs == [True]

    result = await export_flow(Command(resume={"option_id": "approve"}))

    assert _interrupt(result) is None
    assert fake_dspace.runs == [True, False]
    assert "termination" not in result


@pytest.fixture
def short_import_timeout(monkeypatch):
    """`TimeoutPolicy` corto para ImportToDspace. Se pide antes que `export_flow`, que compila el grafo."""
    profile = profiles_module.get_profile("ImportToDspace")
    monkeypatch.setitem(
        profiles_module._PROFILES, "ImportToDspace",
        dataclasses.replace(profile, timeout=TimeoutPolicy(run_timeout=0.05)),
    )


@pytest.mark.asyncio
async def test_import_timeout_is_outcome_unknown_and_never_retried(short_import_timeout, export_flow, fake_dspace, base_state):
    """
    Vence el `TimeoutPolicy` del pivot mientras el hilo sigue esperando a DSpace:
    se informa `IMPORT_OUTCOME_UNKNOWN` (DSpace pudo haber importado) y no se reintenta.
    """
    fake_dspace.real_delay = 0.3
    await export_flow(base_state)

    result = await export_flow(Command(resume={"option_id": "approve"}))

    assert result["termination"]["kind"] == "fatal"
    assert result["termination"]["code"] == "IMPORT_OUTCOME_UNKNOWN"
    assert result["termination"]["node"] == "ImportToDspace"
    assert fake_dspace.runs == [True, False]  # una sola importación definitiva


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("collection", "resume", "expected_runs"),
    [
        (VALID_COLLECTION, {"option_id": "reject"}, [True]),   # rechazo tras el dry-run
        ("123456789/5", {"option_id": "abort"}, []),          # abort en el review del destino
    ],
    ids=["reject_at_approval", "abort_at_target_review"],
)
async def test_human_abort_never_reaches_import(export_flow, fake_dspace, base_state, collection, resume, expected_runs):
    """Ninguna salida del operador distinta de "approve" llega a la importación definitiva."""
    await export_flow({**base_state, "dspace_collection": collection})
    result = await export_flow(Command(resume=resume))

    assert _interrupt(result) is None
    assert fake_dspace.runs == expected_runs
    assert result["termination"]["kind"] == "human_abort"


# ---------------------------------------------------------------------------
# Credenciales y colección
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rejected_credentials_are_fatal(export_flow, fake_dspace, base_state, env_file):
    """D7 de H6: credenciales rechazadas terminan la importación, sin pausar ni llegar al dry-run."""
    _write_env(env_file, "incorrecta")

    result = await export_flow(base_state)

    assert _interrupt(result) is None
    assert (result["termination"]["kind"], result["termination"]["code"]) == ("fatal", "DSPACE_AUTH_REJECTED")
    assert fake_dspace.runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_collection", "expected_error"),
    [
        ("123456789/5", "DSPACE_COLLECTION_INVALID"),                   # handle: solo se aceptan UUID
        ("11111111-2222-3333-4444-555555555555", "DSPACE_COLLECTION_NOT_FOUND"),
    ],
)
async def test_operator_provides_new_collection(export_flow, fake_dspace, base_state, initial_collection, expected_error):
    """Colección inválida o inexistente → pausa → el operador da otro UUID y ese es el que se valida e importa."""
    result = await export_flow({**base_state, "dspace_collection": initial_collection})
    assert _error_code(_interrupt(result)) == expected_error

    result = await export_flow(Command(resume={"option_id": "change_collection", "values": {"collection": OTHER_COLLECTION}}))

    assert _interrupt(result)["kind"] == "approve_import"
    assert result["dspace_collection"] == OTHER_COLLECTION
    assert fake_dspace.fetched[-1] == OTHER_COLLECTION
    assert fake_dspace.configs[-1].collection == OTHER_COLLECTION


@pytest.mark.asyncio
async def test_invalid_review_response_asks_again(export_flow, fake_dspace, base_state):
    """Una respuesta inválida en el review vuelve a preguntar (con feedback) en lugar de romper el grafo (H8)."""
    await export_flow({**base_state, "dspace_collection": "no-es-uuid"})

    result = await export_flow(Command(resume={"option_id": "change_collection"}))  # falta el UUID
    payload = _interrupt(result)

    assert payload["kind"] == "error_review"
    assert "feedback" in payload
    assert fake_dspace.runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_dry_run_auth_error_is_fatal(export_flow, fake_dspace, base_state, status):
    fake_dspace.dry_run = _http_error(status)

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
    ("fetch_error", "dry_run", "node", "option_ids"),
    [
        (_http_error(503), _COMPLETED, "ValidateDspaceTarget", ["retry_later", "abort"]),
        (requests.ConnectionError("connection refused"), _COMPLETED, "ValidateDspaceTarget", ["retry_later", "abort"]),
        (None, _http_error(500), "DryRunImport", ["retry_later", "abort"]),
    ],
    ids=["validation_503", "validation_connection_error", "dry_run_500"],
)
async def test_dspace_unavailable_goes_to_review_and_revalidates(
    fast_retry, export_flow, fake_dspace, base_state, fetch_error, dry_run, node, option_ids,
):
    """D12 de H6: DSpace caído pausa en la revisión del nodo; "retry_later" revalida el destino y sigue."""
    fake_dspace.fetch_error = fetch_error
    fake_dspace.dry_run = dry_run

    payload = _interrupt(await export_flow(base_state))

    assert payload["node"] == f"ErrorReview[{node}]"
    assert _error_code(payload) == "DSPACE_UNAVAILABLE"
    assert [o["id"] for o in payload["options"]] == option_ids

    fake_dspace.fetch_error = None
    fake_dspace.dry_run = _COMPLETED
    fetched_before = len(fake_dspace.fetched)
    result = await export_flow(Command(resume={"option_id": "retry_later"}))

    assert len(fake_dspace.fetched) == fetched_before + 1  # pasó otra vez por ValidateDspaceTarget
    assert _interrupt(result)["kind"] == "approve_import"
    assert False not in fake_dspace.runs


@pytest.mark.asyncio
async def test_approval_shows_the_columns_that_are_not_imported(export_flow, fake_dspace, base_state):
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
async def test_approval_shows_the_batch_summary(export_flow, fake_dspace, base_state, tmp_path):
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
@pytest.mark.parametrize("status", ["FAILED", "UNKNOWN"], ids=["process_failed", "poll_timeout"])
async def test_failed_dry_run_is_fatal_without_approval(export_flow, fake_dspace, base_state, status):
    """Un dry-run FAILED o sin resultado (timeout) termina en fatal DRY_RUN_FAILED con el detalle del log."""
    fake_dspace.dry_run = ImportRun(status, "7", "ERROR: metadata inválida en item_003")

    result = await export_flow(base_state)

    assert _interrupt(result) is None
    assert result["termination"]["code"] == "DRY_RUN_FAILED"
    assert "item_003" in result["termination"]["message"]
    assert fake_dspace.runs == [True]


# ---------------------------------------------------------------------------
# ImportToDspace ya no falla en silencio (regresión de H2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("real", "expected_code"),
    [
        (ImportRun("FAILED", "9", "ERROR en item_001"), "IMPORT_FAILED"),
        (ImportRun("UNKNOWN", "9", "Import timed out after 300s"), "IMPORT_OUTCOME_UNKNOWN"),
        (ImportRun("UNKNOWN", None, "DSpace no devolvió un processId"), "IMPORT_OUTCOME_UNKNOWN"),
        (_http_error(502), "IMPORT_OUTCOME_UNKNOWN"),
        (_http_error(422), "IMPORT_FAILED"),
    ],
    ids=["process_failed", "poll_timeout", "missing_process_id", "launch_502", "launch_rejected"],
)
@pytest.mark.asyncio
async def test_real_import_failure_leaves_fatal_termination(fake_dspace, base_state, real, expected_code):
    """Cada resultado distinto de COMPLETED deja una finalización fatal en lugar de `{}`."""
    fake_dspace.real = real

    result = await import_to_dspace(base_state)

    assert result["termination"]["kind"] == "fatal"
    assert result["termination"]["code"] == expected_code


@pytest.mark.asyncio
@pytest.mark.parametrize(("state_value", "expected"), [(None, True), (False, False)], ids=["default", "explicit_false"])
async def test_exclude_bitstreams_defaults_to_true_but_respects_false(fake_dspace, base_state, state_value, expected):
    """Regresión: `state.get(...) or True` ignoraba un False explícito."""
    state = dict(base_state)
    if state_value is not None:
        state["import_exclude_bitstreams"] = state_value

    await import_to_dspace(state)

    assert fake_dspace.configs[-1].exclude_bitstreams is expected


@pytest.mark.parametrize("missing", ["DSPACE_BASE_URL", "DSPACE_EMAIL", "DSPACE_PASSWORD"])
def test_missing_dspace_setting_raises_missing_credentials(tmp_path, monkeypatch, missing):
    """Sin URL por defecto (D10): si falta cualquiera de las tres variables, no se intenta conectar."""
    values = {
        "DSPACE_BASE_URL": "http://dspace.test/server",
        "DSPACE_EMAIL": "admin@test",
        "DSPACE_PASSWORD": GOOD_PASSWORD,
    }
    del values[missing]
    env_path = tmp_path / ".env"
    env_path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    monkeypatch.delenv(missing, raising=False)

    credentials = client_module.read_dspace_credentials(str(env_path))

    with pytest.raises(client_module.MissingCredentialsError, match=missing):
        client_module.connect_dspace(credentials)


def test_dspace_url_is_used_as_is(tmp_path, monkeypatch):
    """La URL no se reescribe: host.docker.internal solo sirve dentro de un contenedor y localhost solo en el host."""
    env_path = tmp_path / ".env"
    env_path.write_text("DSPACE_BASE_URL=http://host.docker.internal:8080/server/\n")

    credentials = client_module.read_dspace_credentials(str(env_path))

    assert credentials.base_url == "http://host.docker.internal:8080/server"


# ---------------------------------------------------------------------------
# H7: la importación definitiva no se lanza dos veces
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_outcome",
    [_COMPLETED, _http_error(502), ImportRun("UNKNOWN", "9", "timeout"), ImportRun("FAILED", "9", "error en item_001")],
    ids=["completed", "lost_response", "unknown", "failed"],
)
async def test_import_is_never_launched_twice(fake_dspace, base_state, first_outcome):
    """
    Qué verifica: si el nodo se repite (caída antes del checkpoint), no vuelve a lanzar la importación.
    Por qué importa: duplicaría ítems en el repositorio, y eso no se puede deshacer de forma automática.
    """
    fake_dspace.real = first_outcome
    await import_to_dspace(base_state)

    result = await import_to_dspace(base_state)

    assert fake_dspace.runs == [False]
    assert result["termination"]["code"] == "IMPORT_OUTCOME_UNKNOWN"


@pytest.mark.asyncio
async def test_import_is_marked_before_launching(fake_dspace, base_state, tmp_path, monkeypatch):
    """La marca tiene que existir antes del lanzamiento: si no, una caída durante la importación no deja rastro."""
    marked: list[bool] = []

    def run(client, cfg):
        marked.append(len(list(tmp_path.glob("import_launch_*.json"))) == 1)
        return _COMPLETED

    monkeypatch.setattr(import_node_module, "run_import_process", run)
    await import_to_dspace(base_state)
    assert marked == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["saf_content", "collection"])
async def test_another_batch_in_the_same_workspace_is_imported(fake_dspace, base_state, tmp_path, change):
    """
    Qué verifica: la marca de un lote no bloquea a otro con distinto SAF o distinta colección.
    Por qué importa: un segundo lote en el mismo thread reutiliza el `workspace_dir` del estado.
    """
    item = tmp_path / "saf" / "item_000"
    item.mkdir()
    (item / "dublin_core.xml").write_text("lote A")
    await import_to_dspace(base_state)

    if change == "saf_content":
        (item / "dublin_core.xml").write_text("lote B")
        second = base_state
    else:
        second = {**base_state, "dspace_collection": OTHER_COLLECTION}

    assert await import_to_dspace(second) == {}
    assert fake_dspace.runs == [False, False]


@pytest.mark.asyncio
async def test_rejected_launch_can_be_repeated(fake_dspace, base_state):
    """Un 4XX de DSpace garantiza que no hubo efectos: la marca se borra y se puede volver a importar."""
    fake_dspace.real = _http_error(422)
    await import_to_dspace(base_state)
    fake_dspace.real = _COMPLETED

    assert await import_to_dspace(base_state) == {}
    assert fake_dspace.runs == [False, False]


@pytest.mark.asyncio
async def test_import_is_not_launched_without_the_marker(fake_dspace, base_state, tmp_path):
    """Si no se puede escribir la marca no se importa: no habría protección contra una segunda importación."""
    result = await import_to_dspace({**base_state, "workspace_dir": str(tmp_path / "no_existe")})

    assert fake_dspace.runs == []
    assert result["termination"]["code"] == "IMPORT_FAILED"
