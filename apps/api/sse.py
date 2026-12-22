"""
Streaming de eventos de un run por Server-Sent Events.

Algoritmo (lo usan tanto `/api/runs/{id}/events` como la vista web):

1. Se hace `LISTEN run_events` **antes** de leer la base, para no perder un
   evento que se confirme entre la lectura y el LISTEN.
2. Se leen el estado del run y después los eventos con `id > cursor`
   (replay). El orden importa: si el run ya está terminado, su evento final
   ya está confirmado y entra en la lectura de eventos.
3. Se envía cada evento con `id: <run_events.id>`; el navegador recuerda el
   último y lo manda en `Last-Event-ID` si se reconecta.
4. Si el run terminó, se envía `event: close` y se cierra el stream.
5. Si no, se espera un NOTIFY (máx. 15 s). Sin novedades se manda un
   comentario `: ping` para que proxies y navegador no corten la conexión.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Iterable

from packages.platform.db.models import RunEvent
from packages.platform.db.session import get_session_factory
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunStatus
from packages.platform.runs.notify import listen_run_events

HEARTBEAT_SECONDS = 15.0

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    # Evita que un reverse proxy (nginx/Caddy) acumule la respuesta en buffer.
    "X-Accel-Buffering": "no",
}

# Una función de render traduce un evento a uno o más mensajes SSE (evento, data).
SseRender = Callable[[RunEvent], Iterable[tuple[str, str]]]


def format_sse(data: str, *, event: str | None = None, id: int | None = None) -> str:
    """Serializa un mensaje SSE. Cada línea de `data` va en su propio campo `data:`."""
    lines: list[str] = []
    if id is not None:
        lines.append(f"id: {id}")
    if event is not None:
        lines.append(f"event: {event}")
    lines.extend(f"data: {line}" for line in (data.splitlines() or [""]))
    return "\n".join(lines) + "\n\n"


def resolve_cursor(last_event_id: str | None, after: int | None) -> int:
    """Cursor de replay: el mayor entre el header `Last-Event-ID` y el parámetro `after`."""
    candidates = [after or 0]
    if last_event_id and last_event_id.isdigit():
        candidates.append(int(last_event_id))
    return max(candidates)


async def stream_run_events(run_id: uuid.UUID, after_id: int, render: SseRender) -> AsyncIterator[str]:
    async with listen_run_events(run_id) as listener:
        cursor = after_id
        while True:
            async with get_session_factory()() as session:
                run = await runs.get_run(session, run_id)
                events = await runs.list_events(session, run_id, after_id=cursor)
            if run is None:
                yield format_sse("not_found", event="close")
                return

            for event in events:
                for name, data in render(event):
                    yield format_sse(data, event=name, id=event.id)
                cursor = event.id

            if RunStatus(run.status).is_terminal:
                yield format_sse(run.status, event="close")
                return

            if not await listener.wait(HEARTBEAT_SECONDS):
                yield ": ping\n\n"
