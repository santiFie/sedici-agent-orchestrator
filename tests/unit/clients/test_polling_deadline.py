"""
`poll_timeout` es tiempo real: lo que tarda cada request cuenta (H5).

Antes el contador sumaba solo `poll_interval` por iteración, así que con requests lentos el
polling duraba mucho más que `poll_timeout`.
"""

import asyncio
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from packages.bulk_import.clients.crosswalk_client import CrosswalkApiError, CrosswalkClient
from packages.bulk_import.clients.deduplicator_client import DeduplicatorApiError, DeduplicatorClient

REQUEST_SECONDS = 0.05


def _slow_get(body: dict | None, status: int):
    calls: list[float] = []

    async def get(*_args, **_kwargs):
        calls.append(time.monotonic())
        await asyncio.sleep(REQUEST_SECONDS)
        response = MagicMock(spec=httpx.Response)
        response.status_code = status
        response.is_success = status < 400
        response.json.return_value = body
        return response

    get.calls = calls
    return get


@pytest.mark.asyncio
async def test_deduplicator_poll_timeout_counts_request_time():
    client = DeduplicatorClient(base_url="http://localhost:8000", poll_interval=0.01, poll_timeout=0.2)
    get = _slow_get({"status": "IN_PROGRESS", "progress": 10}, 200)

    started = time.monotonic()
    with patch.object(client._session, "get", new=get):
        with pytest.raises(DeduplicatorApiError) as info:
            await client._wait_for_job(job_id=1)
    elapsed = time.monotonic() - started

    assert info.value.timed_out is True
    assert elapsed < 0.2 + 2 * REQUEST_SECONDS + 0.1          # vence cerca del deadline
    assert len(get.calls) <= 4                                 # con el contador viejo habrían sido ~20 consultas
    await client.aclose()


@pytest.mark.asyncio
async def test_crosswalk_poll_timeout_counts_request_time():
    client = CrosswalkClient(base_url="http://localhost:8000", poll_interval=0.01, poll_timeout=0.2)
    get = _slow_get({"status": "IN_PROGRESS", "progress": 0}, 200)

    started = time.monotonic()
    with patch.object(client._session, "get", new=get):
        with pytest.raises(CrosswalkApiError) as info:
            await client._download_result(job_id=1)
    elapsed = time.monotonic() - started

    assert info.value.timed_out is True
    assert elapsed < 0.2 + 2 * REQUEST_SECONDS + 0.1
    assert len(get.calls) <= 4
    await client.aclose()


@pytest.mark.asyncio
async def test_zero_poll_timeout_fails_without_polling():
    client = DeduplicatorClient(base_url="http://localhost:8000", poll_timeout=0)
    get = _slow_get({"status": "FINISHED"}, 200)

    with patch.object(client._session, "get", new=get):
        with pytest.raises(DeduplicatorApiError):
            await client._wait_for_job(job_id=1)

    assert get.calls == []
    await client.aclose()
