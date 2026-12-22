"""Formato de mensajes SSE y cursor de replay."""

import pytest

from apps.api.sse import format_sse, resolve_cursor

pytestmark = pytest.mark.unit


def test_format_sse_with_id_and_event():
    assert format_sse('{"a": 1}', event="progress", id=7) == 'id: 7\nevent: progress\ndata: {"a": 1}\n\n'


def test_format_sse_splits_multiline_data():
    # Cada línea va en su propio campo `data:`; el navegador las vuelve a unir con \n.
    assert format_sse("<li>\n  hola\n</li>") == "data: <li>\ndata:   hola\ndata: </li>\n\n"


def test_format_sse_empty_data():
    assert format_sse("") == "data: \n\n"


@pytest.mark.parametrize(
    "last_event_id, after, expected",
    [
        (None, None, 0),
        ("12", None, 12),
        (None, 30, 30),
        ("40", 30, 40),      # el navegador ya vio más que lo renderizado
        ("10", 30, 30),
        ("basura", 5, 5),
    ],
)
def test_resolve_cursor(last_event_id, after, expected):
    assert resolve_cursor(last_event_id, after) == expected
