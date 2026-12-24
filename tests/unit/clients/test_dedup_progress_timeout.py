"""
Timeout por falta de progreso del cliente del deduplicador (H5).

El deduplicador compara todos contra todos y con un export grande de SEDICI dura de minutos a
horas: no hay un tope de tiempo que sirva. Se espera mientras `progress` cambie y se falla si
deja de cambiar.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import JobTimedOut, ResourceNotFound, ServiceFailed, ServiceUnavailable


def _job(status: str = "IN_PROGRESS", progress: float = 0.0, **extra) -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.is_success = True
    response.status_code = 200
    response.json.return_value = {"status": status, "progress": progress, **extra}
    return response


def _client(**kwargs) -> DeduplicatorClient:
    return DeduplicatorClient(base_url="http://localhost:8000", poll_interval=0.01, **kwargs)


class TestEstimateStallTimeout:

    @pytest.mark.parametrize(
        ("csv1", "csv2", "expected"),
        [
            (None, None, 120.0),            # sin tamaños: el piso
            (473, 100, 120.0),
            (10_000, 1_000, 120.0),         # export de 10.000 filas: un paso dura ~0,5 s
            (200_000, 1_000, 120.0),        # un paso son 20 filas: ~10 s
            (10_000, 20_000, 120.0),        # un paso ~10 s
            (200_000, 20_000, 2000.6),      # un paso ~200 s: el umbral crece con el tamaño
        ],
    )
    def test_values(self, csv1, csv2, expected):
        assert DeduplicatorClient.estimate_stall_timeout(csv1, csv2) == pytest.approx(expected, rel=0.01)

    def test_never_below_the_floor(self):
        assert DeduplicatorClient.estimate_stall_timeout(1, 1) == DeduplicatorClient.STALL_FLOOR_S


@pytest.mark.asyncio
async def test_job_that_keeps_advancing_is_never_cut_off():
    """El job tarda más que `stall_timeout` en total, pero avanza en cada consulta: termina bien."""
    client = _client(stall_timeout=0.05)
    steps = iter([_job(progress=p) for p in (1, 2, 3, 4, 5, 6, 7, 8)] + [_job("FINISHED", 100)])

    async def get(*_a, **_k):
        await asyncio.sleep(0.02)
        return next(steps)

    with patch.object(client._session, "get", new=get):
        await client._wait_for_job(job_id=1)   # ~9 × 0,03 s = 0,27 s > stall_timeout


@pytest.mark.asyncio
async def test_job_without_progress_fails_with_timed_out_and_is_cancelled(no_real_job_cancellation):
    client = _client(stall_timeout=0.1)

    with patch.object(client._session, "get", return_value=_job(progress=42.0)):
        with pytest.raises(JobTimedOut, match="no avanzó") as info:
            await client._wait_for_job(job_id=9)

    assert info.value.job_cancelled is True
    assert info.value.job_id == 9
    assert "42.00%" in str(info.value)
    no_real_job_cancellation.assert_awaited_once_with(9)


@pytest.mark.asyncio
async def test_stall_threshold_comes_from_the_job_sizes():
    """Un job grande tolera más tiempo sin cambios que `stall_timeout` mínimo: no se corta por estimar mal."""
    client = _client()
    with patch.object(DeduplicatorClient, "estimate_stall_timeout", return_value=0.05) as estimate, \
         patch.object(client._session, "get", return_value=_job(progress=1.0)):
        with pytest.raises(JobTimedOut):
            await client._wait_for_job(job_id=1, csv1_length=200_000, csv2_length=1_000)

    estimate.assert_called_once_with(200_000, 1_000)


@pytest.mark.asyncio
async def test_on_progress_is_called_at_start_and_on_every_change_only():
    client = _client(stall_timeout=5)
    steps = iter([_job(progress=10), _job(progress=10), _job(progress=20), _job("FINISHED", 100)])
    seen: list[float] = []

    with patch.object(client._session, "get", side_effect=lambda *_a, **_k: next(steps)):
        await client._wait_for_job(job_id=1, on_progress=seen.append)

    assert seen == [0.0, 10.0, 20.0]


@pytest.mark.asyncio
async def test_absolute_ceiling_is_optional_but_still_works(no_real_job_cancellation):
    client = _client(poll_timeout=0.05, stall_timeout=100)
    steps = iter(_job(progress=float(i)) for i in range(1000))   # siempre avanza

    with patch.object(client._session, "get", side_effect=lambda *_a, **_k: next(steps)):
        with pytest.raises(JobTimedOut, match="no terminó") as info:
            await client._wait_for_job(job_id=3)

    assert info.value.job_cancelled is True
    no_real_job_cancellation.assert_awaited_once_with(3)


@pytest.mark.asyncio
async def test_cancelling_the_wait_cancels_the_job_and_propagates(no_real_job_cancellation):
    """El `idle_timeout` del nodo cancela la tarea: el job no tiene por qué seguir en el backend."""
    client = _client(stall_timeout=100)

    async def never(*_a, **_k):
        await asyncio.sleep(3600)

    with patch.object(client._session, "get", new=never):
        task = asyncio.create_task(client._wait_for_job(job_id=5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    no_real_job_cancellation.assert_awaited_once_with(5)


@pytest.mark.asyncio
async def test_failed_and_cancelled_jobs_are_not_cancelled_again(no_real_job_cancellation):
    client = _client(stall_timeout=100)
    with patch.object(client._session, "get", return_value=_job("FAILED", observations="boom")):
        with pytest.raises(ServiceFailed, match="falló en el servidor: boom"):
            await client._wait_for_job(job_id=1)

    no_real_job_cancellation.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_job_is_best_effort_and_never_raises():
    """`_cancel_job` real (sin el parche del conftest): un error de red no tapa el error original."""
    client = _client()
    with patch.object(DeduplicatorClient, "_cancel_job", DeduplicatorClient.__dict__["_cancel_job"]), \
         patch.object(client._session, "patch", side_effect=httpx.ConnectError("sin red")):
        await client._cancel_job(1)   # no lanza


@pytest.mark.asyncio
async def test_detect_duplicates_passes_sizes_and_callback_to_the_wait():
    """Los tamaños salen de la respuesta del `POST` (el backend devuelve `csv1_length` y `csv2_length`)."""
    client = _client()
    client._authenticated = True
    with patch.object(client, "_post_job", new=AsyncMock(return_value={"id": 4, "csv1_length": 10_000, "csv2_length": 700})), \
         patch.object(client, "_wait_for_job", new=AsyncMock()) as wait, \
         patch.object(client, "_download_results", new=AsyncMock(return_value=b"ok")):
        callback = MagicMock()
        result = await client.detect_duplicates("a.csv", "b.csv", "fuente", on_progress=callback)

    assert result == b"ok"
    wait.assert_awaited_once_with(4, csv1_length=10_000, csv2_length=700, on_progress=callback)


@pytest.mark.asyncio
async def test_network_blip_while_polling_does_not_abort_the_wait():
    """Un corte de red de una consulta no pierde el job: se sigue consultando y termina bien."""
    client = _client(stall_timeout=5)
    steps = iter([_job(progress=10), httpx.ConnectError("sin red"), _job(progress=60), _job("FINISHED", 100)])

    def get(*_a, **_k):
        step = next(steps)
        if isinstance(step, Exception):
            raise step
        return step

    with patch.object(client._session, "get", side_effect=get):
        await client._wait_for_job(job_id=1)


@pytest.mark.asyncio
async def test_backend_that_never_comes_back_is_unavailable_and_not_cancelled(no_real_job_cancellation):
    """
    Sin respuesta (o con 503) vence `stall_timeout`, pero no se pide cancelar: el job puede seguir vivo
    en el backend y queda para retomarlo (H7). Es `ServiceUnavailable` (D4 de la spec 018): la
    `RetryPolicy` del nodo lo reintenta y el registro retoma el mismo job.
    """
    client = _client(stall_timeout=0.1)

    with patch.object(client._session, "get", side_effect=httpx.ConnectError("conexión rechazada")):
        with pytest.raises(ServiceUnavailable, match="no respondió durante") as info:
            await client._wait_for_job(job_id=2)

    assert info.value.job_id == 2

    unavailable = MagicMock(spec=httpx.Response)
    unavailable.is_success = False
    unavailable.status_code = 503
    unavailable.text = "unavailable"
    with patch.object(client._session, "get", return_value=unavailable):
        with pytest.raises(ServiceUnavailable, match="HTTP 503") as info:
            await client._wait_for_job(job_id=2)
    assert info.value.http_status == 503
    no_real_job_cancellation.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_transient_status_error_still_aborts_immediately():
    client = _client(stall_timeout=100)
    forbidden = MagicMock(spec=httpx.Response)
    forbidden.is_success = False
    forbidden.status_code = 404
    forbidden.text = "no encontrado"

    with patch.object(client._session, "get", return_value=forbidden):
        with pytest.raises(ResourceNotFound, match="Error al consultar el estado de la deduplicación 5: HTTP 404") as info:
            await client._wait_for_job(job_id=5)

    assert info.value.http_status == 404
