"""
Tests del reintento de los enrichers (H5): solo errores transitorios y `Retry-After`.

Los pedidos pasan por un `httpx.MockTransport`, así que se ejercitan el
`raise_for_status` y el decorador `retry_transient` reales.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import pytest
from tenacity import RetryCallState

import packages.bulk_import.clients.enrichers.base_enricher as base_module
from packages.bulk_import.clients.enrichers.base_enricher import MAX_RETRY_AFTER_SECONDS, retry_after_seconds
from packages.bulk_import.clients.enrichers.crossref_enricher import CrossrefEnricher

_OK_BODY = {"status": "ok", "message": {"title": ["Un título"], "author": [], "published": {"date-parts": [[2024]]}}}


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    """El backoff exponencial espera 2 s como mínimo: en los tests no se espera."""
    monkeypatch.setattr(base_module, "_BACKOFF", lambda _state: 0.0)


def _enricher(handler) -> tuple[CrossrefEnricher, list[int]]:
    calls: list[int] = []

    def counting(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return handler(len(calls), request)

    enricher = CrossrefEnricher(email="t@example.org")
    enricher._session = httpx.AsyncClient(transport=httpx.MockTransport(counting))
    return enricher, calls


@pytest.mark.asyncio
async def test_429_with_retry_after_is_retried():
    enricher, calls = _enricher(
        lambda n, _r: httpx.Response(429, headers={"Retry-After": "0"}) if n == 1 else httpx.Response(200, json=_OK_BODY)
    )

    result = await enricher.enrich_by_doi("10.1000/x")

    assert len(calls) == 2
    assert result  # llegó el segundo intento
    await enricher.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 500])
async def test_non_transient_status_is_not_retried(status):
    """Repetir un 4xx (o un 500) da el mismo resultado: se falla en el primer intento."""
    enricher, calls = _enricher(lambda _n, _r: httpx.Response(status))

    with pytest.raises(httpx.HTTPStatusError):
        await enricher._get("/works/10.1000/x")

    assert len(calls) == 1
    await enricher.aclose()


@pytest.mark.asyncio
async def test_503_is_retried_until_attempts_run_out():
    enricher, calls = _enricher(lambda _n, _r: httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await enricher._get("/works/10.1000/x")

    assert len(calls) == 3
    await enricher.aclose()


@pytest.mark.asyncio
async def test_network_error_is_retried():
    def handler(n, request):
        if n == 1:
            raise httpx.ConnectError("sin red", request=request)
        return httpx.Response(200, json=_OK_BODY)

    enricher, calls = _enricher(handler)

    assert await enricher._get("/works/10.1000/x") == _OK_BODY
    assert len(calls) == 2
    await enricher.aclose()


@pytest.mark.asyncio
async def test_404_still_returns_empty_without_retry():
    enricher, calls = _enricher(lambda _n, _r: httpx.Response(404))

    assert await enricher._get("/works/10.1000/x") == {}
    assert len(calls) == 1
    await enricher.aclose()


# ---------------------------------------------------------------------------
# Retry-After
# ---------------------------------------------------------------------------

def _status_error(status: int, retry_after: str | None = None) -> httpx.HTTPStatusError:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    response = httpx.Response(status, headers=headers, request=httpx.Request("GET", "http://x"))
    return httpx.HTTPStatusError("x", request=response.request, response=response)


def test_retry_after_in_seconds():
    assert retry_after_seconds(_status_error(429, "7")) == 7.0


def test_retry_after_as_http_date():
    when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    assert 15 < retry_after_seconds(_status_error(503, when)) <= 20


@pytest.mark.parametrize("exc", [
    _status_error(429),                      # sin header
    _status_error(429, "pronto"),            # ilegible
    _status_error(500, "5"),                 # solo se lee en 429/503
    httpx.ConnectError("x"),                 # sin respuesta
    None,
])
def test_retry_after_ignored(exc):
    assert retry_after_seconds(exc) is None


def test_wait_uses_retry_after_with_a_cap():
    def state_for(exc):
        state = RetryCallState(retry_object=None, fn=None, args=(), kwargs={})
        state.set_exception((type(exc), exc, None))
        return state

    assert base_module._wait(state_for(_status_error(429, "5"))) == 5.0
    assert base_module._wait(state_for(_status_error(429, "3600"))) == MAX_RETRY_AFTER_SECONDS
    # Sin Retry-After vuelve al backoff exponencial
    assert base_module._wait(state_for(_status_error(503))) == 0.0
