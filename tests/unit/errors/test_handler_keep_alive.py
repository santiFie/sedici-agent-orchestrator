"""
Mitigación del bug de LangGraph que pierde la pausa de una revisión humana.

El `PregelRunner` recuerda por `id(exc)` las excepciones que mandó al
`error_handler`. Si una se libera, un `GraphInterrupt` posterior puede reutilizar
su id y LangGraph no pausa (ver el docstring de `packages/bulk_import/errors/handler.py`). El
`error_handler` mantiene viva la excepción que tradujo, así su id no se libera.
"""

from __future__ import annotations

import gc
import weakref

import pytest
from langgraph.errors import NodeError

import packages.bulk_import.errors.handler as handler_module
from packages.bulk_import.clients.deduplicator_client import DeduplicatorApiError
from packages.bulk_import.errors.handler import error_handler

_STATE = {"node_errors": {}}


def _raised(exc: BaseException) -> BaseException:
    """La excepción con traceback, como la recibe el handler desde un nodo."""
    try:
        raise exc
    except BaseException as caught:  # noqa: BLE001
        return caught


@pytest.fixture(autouse=True)
def empty_keep_alive(monkeypatch):
    monkeypatch.setattr(handler_module, "_keep_alive", handler_module.collections.deque(maxlen=3))


def test_handled_exception_stays_alive_without_traceback():
    """Una excepción clasificada sigue viva después del handler, y sin sus frames."""
    exc = _raised(DeduplicatorApiError("El proceso de deduplicación 1 fue cancelado.", job_id=1))
    ref = weakref.ref(exc)
    exc_id = id(exc)

    error_handler(_STATE, NodeError(node="Deduplicate", error=exc))
    del exc
    gc.collect()

    assert ref() is not None, "la excepción manejada se liberó: su id podría reutilizarse"
    assert id(ref()) == exc_id
    assert ref().__traceback__ is None


def test_unclassified_exception_is_reraised_intact_and_not_retained():
    """Una excepción que nadie clasifica se relanza con su traceback y no se guarda."""
    exc = _raised(RuntimeError("bug"))

    with pytest.raises(RuntimeError) as info:
        error_handler(_STATE, NodeError(node="Deduplicate", error=exc))

    assert info.value is exc
    assert exc.__traceback__ is not None
    assert list(handler_module._keep_alive) == []


def test_keep_alive_is_bounded():
    """En un servidor con muchas ejecuciones, la cola no crece sin límite."""
    for job_id in range(5):
        exc = DeduplicatorApiError(f"cancelado {job_id}", job_id=job_id)
        error_handler(_STATE, NodeError(node="Deduplicate", error=exc))

    assert [e.job_id for e in handler_module._keep_alive] == [2, 3, 4]
