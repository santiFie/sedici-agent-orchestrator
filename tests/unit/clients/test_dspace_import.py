"""
Tests de `SafImporter` (spec 020, D4 a D7): un lote se envía a DSpace como máximo una vez y el
resultado dice la verdad.

Por qué importa: una importación repetida duplica ítems en el repositorio institucional, y tratar un
resultado desconocido como un fallo lleva a repetirla.

DSpace se simula a nivel de la sesión HTTP (`dspace_server.py`) y el reloj es falso: ningún test espera.
`server.launches` cuenta los envíos que DSpace pudo haber procesado.
"""

from __future__ import annotations

import io
import json
import logging
import zipfile

import pytest
import requests

import packages.clients.dspace_import as module
from packages.clients.dspace import DSpaceClient
from packages.clients.dspace_import import SafBatch, SafImporter, zip_saf
from packages.clients.errors import AuthRejected, ServiceFailed, ServiceUnavailable

from .dspace_server import BASE_URL, MAPFILE, FakeDSpaceServer, ProcessDied

COLLECTION = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"
OTHER_COLLECTION = "0f6c7b1e-2a3d-4c5e-8f9a-1b2c3d4e5f60"
NODE_TIMEOUT = 420  # `TimeoutPolicy` de los nodos que importan (errors/profiles.py)


class FakeClock:
    """Reemplaza al módulo `time`: dormir adelanta el reloj."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds

    def spend(self, seconds: float, outcome=None):
        """Paso del guion: DSpace tarda `seconds` y después responde `outcome`."""
        def step():
            self.now += seconds
            return outcome
        return step


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(module, "time", fake)
    return fake


@pytest.fixture
def server(clock):
    return FakeDSpaceServer()


@pytest.fixture
def saf(tmp_path):
    saf_dir = tmp_path / "saf"
    for name, files in {
        "item_000": {"dublin_core.xml": "<dublin_core/>", "contents": "license.txt\n"},
        "item_001": {"dublin_core.xml": "<dublin_core>b</dublin_core>"},
    }.items():
        (saf_dir / name).mkdir(parents=True)
        for filename, content in files.items():
            (saf_dir / name / filename).write_text(content)
    return saf_dir


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def run(server, saf, workspace, tmp_path):
    """Importa el lote con un cliente nuevo, como lo haría el nodo cada vez que corre."""
    def _run(collection: str = COLLECTION, client=None):
        importer = SafImporter(client or server.client())
        return importer.import_batch(
            SafBatch(str(saf), collection), workspace=str(workspace), mapfile_path=str(tmp_path / "out" / "mapfile.txt"),
        )
    return _run


def _records(workspace):
    return sorted(workspace.glob("import_launch_*.json"))


# ─── Camino feliz ─────────────────────────────────────────────────────────────


def test_import_sends_the_batch_and_saves_the_mapfile(run, server, workspace, tmp_path):
    result = run()

    assert (result.status, result.process_id, result.mapfile) == ("COMPLETED", "42", MAPFILE)
    assert (tmp_path / "out" / "mapfile.txt").read_text() == MAPFILE
    assert len(server.launches) == 1
    record = json.loads(_records(workspace)[0].read_text())
    assert (record["process_id"], record["base_url"], record["collection"]) == ("42", BASE_URL, COLLECTION)


@pytest.mark.parametrize("exclude, expected", [(True, ["-a", "-z", "-c", "-x"]), (False, ["-a", "-z", "-c"])])
def test_script_parameters(saf, exclude, expected):
    batch = SafBatch(str(saf), COLLECTION, exclude_bitstreams=exclude)
    assert [p["name"] for p in batch.parameters(validate_only=False)] == expected
    assert "-v" in [p["name"] for p in batch.parameters(validate_only=True)]


def test_zip_keeps_the_saf_layout(saf):
    with zipfile.ZipFile(io.BytesIO(zip_saf(str(saf)))) as archive:
        assert sorted(archive.namelist()) == [
            "item_000/contents", "item_000/dublin_core.xml", "item_001/dublin_core.xml",
        ]


def test_invalid_batches_are_rejected(saf, tmp_path):
    with pytest.raises(ValueError):
        SafBatch(str(saf), "123456789/5")
    with pytest.raises(FileNotFoundError):
        SafBatch(str(tmp_path / "no_existe"), COLLECTION)


# ─── US1: un solo envío ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "step, expected_status, expected_process",
    [
        ("login", "COMPLETED", "42"),   # no se había enviado: ahora sí
        ("launch", "UNKNOWN", None),    # se envió, sin saber el id
        ("process", "COMPLETED", "42"),
        ("files", "COMPLETED", "42"),
        ("mapfile", "COMPLETED", "42"),
    ],
)
def test_batch_is_sent_once_even_if_the_worker_dies(run, server, tmp_path, step, expected_status, expected_process):
    """El worker muere en `step` y la importación se repite, como con «Retomar»."""
    server.script[step] = [ProcessDied()]
    with pytest.raises(ProcessDied):
        run()

    result = run()

    assert len(server.launches) == 1
    assert (result.status, result.process_id) == (expected_status, expected_process)
    assert (tmp_path / "out" / "mapfile.txt").exists() == (expected_status == "COMPLETED")


def test_record_exists_before_sending(run, server, workspace):
    seen = []
    server.script["launch"] = [lambda: seen.append(len(_records(workspace)))]
    run()
    assert seen == [1]


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED"])
def test_repeating_a_finished_import_reports_the_real_result(run, server, status):
    server.process_status = status
    first = run()
    assert run() == first
    assert first.status == status and len(server.launches) == 1


@pytest.mark.parametrize("change", ["content", "collection"])
def test_another_batch_in_the_same_workspace_is_sent(run, server, saf, workspace, change):
    run()
    if change == "content":
        (saf / "item_000" / "dublin_core.xml").write_text("<otro/>")
    result = run(OTHER_COLLECTION if change == "collection" else COLLECTION)
    assert result.status == "COMPLETED"
    assert len(server.launches) == len(_records(workspace)) == 2


def test_import_is_not_sent_without_the_record(run, server, workspace):
    workspace.rmdir()
    result = run()
    assert result.status == "FAILED" and "registro" in result.detail
    assert server.launches == []


def test_failed_zip_does_not_block_the_batch(run, server, workspace, monkeypatch):
    def broken(_saf_dir):
        raise OSError("disco lleno")

    with monkeypatch.context() as patch:
        patch.setattr(module, "zip_saf", broken)
        assert run().status == "FAILED"
    assert _records(workspace) == []
    assert run().status == "COMPLETED"


def test_unsaved_process_id_is_reported_and_the_wait_goes_on(run, server, workspace, monkeypatch, caplog):
    """Sin el id en el registro, una repetición no reenvía: informa un resultado desconocido."""
    def broken(*_args):
        raise OSError("disco lleno")

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", broken)
        with caplog.at_level(logging.WARNING, logger="packages.clients"):
            assert run().status == "COMPLETED"
    assert "No se pudo guardar el id del proceso 42" in caplog.text
    assert run().status == "UNKNOWN"
    assert len(server.launches) == 1


def test_record_name_matches_the_ones_from_before(saf, workspace, run, server):
    """
    El nombre se calculó con el código anterior a la spec 020. Si cambia, los registros existentes
    dejan de reconocerse y sus lotes se importarían otra vez.
    """
    old = workspace / "import_launch_b9ec38ba37575b88.json"
    old.write_text(json.dumps({
        "launched_at": "2026-12-15T10:00:00+00:00", "collection": COLLECTION, "saf_dir": str(saf),
    }))
    result = run()
    assert (result.status, result.process_id) == ("UNKNOWN", None)
    assert str(old) in result.detail
    assert server.calls == []


@pytest.mark.parametrize("content", ["", "{no es json", '{"collection": "x"}', "\udcff"])
def test_unreadable_record_counts_as_sent(run, server, workspace, content):
    run()
    _records(workspace)[0].write_bytes(content.encode("utf-8", errors="surrogateescape"))
    assert run().status == "UNKNOWN"
    assert len(server.launches) == 1


def test_process_of_another_dspace_is_not_queried(run, server):
    """El mismo id en otro DSpace es otro proceso."""
    run()
    calls = len(server.calls)
    other = DSpaceClient("http://otro.test/server", "admin@test", "secreto")
    other.session.mount("http://", server)
    result = run(client=other)
    assert (result.status, result.process_id) == ("UNKNOWN", "42")
    assert len(server.calls) == calls


@pytest.mark.parametrize("script", [{"process": [404]}, {"process": [401], "login": [401]}, {"process": [403]}])
def test_resuming_never_reports_a_sent_batch_as_failed(run, server, script):
    server.script["process"] = [ProcessDied()]
    with pytest.raises(ProcessDied):
        run()
    server.script.update(script)
    result = run()
    assert (result.status, result.process_id) == ("UNKNOWN", "42")
    assert len(server.launches) == 1


# ─── US2: falló o no se sabe ──────────────────────────────────────────────────


@pytest.mark.parametrize("script", [{"login": [401]}, {"login": [503]}, {"status": [404]},
                                    {"status": [requests.ConnectionError("caído")]}])
def test_failure_before_sending(run, server, workspace, script):
    server.script.update(script)
    assert run().status == "FAILED"
    assert server.launches == [] and _records(workspace) == []


@pytest.mark.parametrize("outcome", [400, 403, 404, 405, 422])
def test_rejected_import_can_be_repeated(run, server, workspace, outcome):
    server.script["launch"] = [outcome]
    result = run()
    assert result.status == "FAILED" and str(outcome) in result.detail
    assert _records(workspace) == []
    assert run().status == "COMPLETED"


def test_rejected_credentials_while_sending_can_be_repeated(run, server, workspace):
    """La sesión venció y DSpace rechazó el nuevo login: el pedido original no se procesó."""
    server.script["launch"] = [401]
    server.script["login"] = [None, 401]
    assert run().status == "FAILED"
    assert server.launches == [] and _records(workspace) == []


@pytest.mark.parametrize(
    "outcome",
    [408, 429, 500, 502, 503, 504, requests.ReadTimeout("lento"), requests.ConnectionError("corte"),
     requests.exceptions.ChunkedEncodingError("corte"), (202, "<html>"), (202, {}), (202, {"processId": None})],
)
def test_lost_response_is_unknown_and_never_sent_again(run, server, workspace, outcome):
    server.script["launch"] = [outcome]
    assert run().status == "UNKNOWN"
    assert len(_records(workspace)) == 1
    launches = server.calls.count("launch")
    assert run().status == "UNKNOWN"
    assert server.calls.count("launch") == launches == 1


@pytest.mark.parametrize("outcome", [503, 500, requests.ConnectionError("corte"), requests.ReadTimeout("lento")])
def test_short_outage_does_not_end_the_wait(run, server, outcome, caplog):
    server.script["process"] = [(200, {"processStatus": "RUNNING"}), outcome, outcome, outcome]
    with caplog.at_level(logging.WARNING, logger="packages.clients"):
        assert run().status == "COMPLETED"
    assert caplog.text.count("se sigue esperando") == 1


def test_expired_session_during_the_wait_is_renewed(run, server):
    server.script["process"] = [(200, {"processStatus": "RUNNING"}), 401]
    assert run().status == "COMPLETED"
    assert server.calls.count("login") == 2


def test_wait_ends_at_the_deadline_with_the_process_id(run, server, clock):
    server.process_status = "RUNNING"
    started = clock.now
    result = run()
    assert (result.status, result.process_id) == ("UNKNOWN", "42")
    assert "RUNNING" in result.detail
    assert clock.now - started == pytest.approx(300)


def test_outage_until_the_deadline_is_unknown(run, server, clock):
    server.script["process"] = [503] * 1000
    result = run()
    assert (result.status, result.process_id) == ("UNKNOWN", "42")
    assert "503" in result.detail


def test_slow_upload_shortens_the_wait(run, server, clock):
    """Si la espera llegara al plazo del nodo, el error saldría sin el id del proceso."""
    server.script["launch"] = [clock.spend(100)]
    server.process_status = "RUNNING"
    started = clock.now
    assert run().process_id == "42"
    assert clock.now - started == pytest.approx(345)


def test_slow_downloads_end_before_the_node_timeout(run, server, clock, caplog):
    """Peor caso: envío lento, el proceso termina sobre el plazo y cada descarga agota su timeout."""
    server.script["launch"] = [clock.spend(100)]
    server.script["process"] = [clock.spend(244)]
    server.script["files"] = [clock.spend(15)]
    server.script["mapfile"] = [clock.spend(15, requests.ReadTimeout("lento"))]
    started = clock.now
    assert run().status == "COMPLETED"
    assert clock.now - started < NODE_TIMEOUT
    assert {timeout for step, timeout in server.timeouts if step in ("process", "files", "mapfile")} == {(5.0, 10.0)}


def test_downloads_do_not_start_after_the_limit(run, server, clock, caplog):
    server.script["process"] = [clock.spend(401)]
    with caplog.at_level(logging.WARNING, logger="packages.clients"):
        assert run().status == "COMPLETED"
    assert "files" not in server.calls and "proceso 42" in caplog.text


@pytest.mark.parametrize("step", ["files", "mapfile"])
@pytest.mark.parametrize("outcome", [500, 404, requests.ConnectionError("corte")])
def test_missing_mapfile_does_not_change_the_result(run, server, tmp_path, caplog, step, outcome):
    server.script[step] = [outcome]
    with caplog.at_level(logging.WARNING, logger="packages.clients"):
        result = run()
    assert (result.status, result.mapfile) == ("COMPLETED", None)
    assert "falta el mapfile" in caplog.text and "proceso 42" in caplog.text
    assert not (tmp_path / "out" / "mapfile.txt").exists()


def test_mapfile_that_cannot_be_written_is_a_warning(run, server, tmp_path, caplog):
    (tmp_path / "out").write_text("un archivo donde va el directorio")
    with caplog.at_level(logging.WARNING, logger="packages.clients"):
        result = run()
    assert (result.status, result.mapfile) == ("COMPLETED", MAPFILE)
    assert "No se pudo guardar el mapfile" in caplog.text


def test_failed_process_keeps_the_mapfile_and_the_end_of_the_log(run, server, workspace, tmp_path):
    """Pudo haber creado parte de los ítems: el mapfile dice cuáles, y el lote no se reenvía."""
    server.process_status = "FAILED"
    result = run()
    assert (result.status, result.process_id, result.mapfile) == ("FAILED", "42", MAPFILE)
    assert result.detail.splitlines() == [f"línea {n}" for n in range(11, 31)]
    assert (tmp_path / "out" / "mapfile.txt").exists()
    assert len(_records(workspace)) == 1


def test_unexpected_final_status_is_unknown(run, server):
    server.process_status = "CANCELLED"
    assert run().status == "UNKNOWN"


# ─── Prueba en seco ───────────────────────────────────────────────────────────


@pytest.fixture
def dry_run(server, saf):
    return lambda: SafImporter(server.client()).dry_run(SafBatch(str(saf), COLLECTION))


def test_dry_run_leaves_no_trace(dry_run, server, workspace, caplog):
    with caplog.at_level(logging.WARNING, logger="packages.clients"):
        result = dry_run()
    assert (result.status, result.process_id, result.mapfile) == ("COMPLETED", "42", None)
    assert b'"-v"' in server.launches[0]
    assert _records(workspace) == [] and caplog.text == ""
    assert "mapfile" not in server.calls


@pytest.mark.parametrize(
    "script, expected",
    [({"login": [401]}, AuthRejected), ({"login": [503]}, ServiceUnavailable), ({"launch": [503]}, ServiceUnavailable)],
)
def test_dry_run_raises_so_the_node_can_retry(dry_run, server, script, expected):
    server.script.update(script)
    with pytest.raises(expected):
        dry_run()


@pytest.mark.parametrize(
    "outcomes, expected",
    [([503] * 200, ServiceUnavailable), ([500] * 200, ServiceFailed), ([403], AuthRejected)],
)
def test_dry_run_raises_when_dspace_goes_down_while_waiting(dry_run, server, outcomes, expected):
    server.script["process"] = outcomes
    with pytest.raises(expected):
        dry_run()


def test_dry_run_that_never_ends_is_unknown_even_after_an_outage(dry_run, server):
    """Un corte ya superado no convierte a un proceso lento en un DSpace caído."""
    server.script["process"] = [503] * 5
    server.process_status = "RUNNING"
    result = dry_run()
    assert (result.status, result.process_id) == ("UNKNOWN", "42")


def test_failed_dry_run_brings_the_log(dry_run, server):
    server.process_status = "FAILED"
    result = dry_run()
    assert (result.status, result.process_id) == ("FAILED", "42")
    assert result.detail.endswith("línea 30")


def test_dry_run_without_process_id_is_unknown(dry_run, server):
    server.script["launch"] = [(202, "")]
    assert dry_run().status == "UNKNOWN"
