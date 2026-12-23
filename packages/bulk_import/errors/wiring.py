"""
Cableado del manejo de errores en los subgrafos (D8, D11, D20, D27).

Tres helpers para que los subgrafos no repitan la configuración que ya declara
el registro de perfiles:

  - `add_node`:          agrega un nodo con su `RetryPolicy` y, si es una hoja
                         que sabe clasificar, el `error_handler` (D27). Además registra
                         sus éxitos después de una recuperación (`track_recovery`, D-E).
  - `add_error_edges`:   arista de salida con el router de escalamiento: sigue a
                         `next_node`, va al agente o a la revisión, o corta a END.
  - `add_error_review`:  agrega el `ErrorReview[<nodo>]` de un nodo con revisión (D20).

`set_node_defaults` no se usa: cada nodo tiene su propia política según su perfil,
y los valores por defecto no se heredan en los subgrafos (§7).
"""

from __future__ import annotations

import functools
import inspect
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from langgraph.graph import StateGraph
from langgraph.runtime import get_runtime

from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.escalation import error_destinations, make_error_router
from packages.bulk_import.errors.profiles import node_options
from packages.bulk_import.errors.recovery import RecoveryEvent, last_event, recovery_event, with_events
from packages.bulk_import.errors.review import ErrorReview, OptionHandler, Presenter


def add_node(graph: StateGraph, name: str, action: Callable[..., Any], **kwargs: Any) -> None:
    """`graph.add_node` con el manejo de errores del perfil de `name` y sus eventos de recuperación."""
    graph.add_node(name, track_recovery(name, action), **node_options(name), **kwargs)


def _succeeded(name: str, result: Any) -> bool:
    """True si el nodo terminó bien: un update sin error propio abierto ni finalización."""
    return (
        isinstance(result, dict)
        and (result.get("node_errors") or {}).get(name) is None
        and "termination" not in result
    )


def _node_attempt() -> int:
    """Intento actual del nodo según LangGraph (1 si no hubo reintentos de la `RetryPolicy`)."""
    info = get_runtime().execution_info
    return info.node_attempt if info is not None else 1


def success_events(name: str, state: Mapping[str, Any]) -> list[RecoveryEvent]:
    """
    Eventos de un nodo que terminó bien (D-E):
      - después de reintentos de su `RetryPolicy` → nivel 0 `resolved` (sin code: LangGraph no
        guarda la excepción absorbida);
      - después de que el operador eligió reintentar → nivel 2 `resolved`, con el tiempo de recuperación.
    """
    events = []
    attempt = _node_attempt()
    if attempt > 1:
        events.append(recovery_event(name, 0, "resolved", attempts=attempt))
    previous = last_event(state, name)
    if previous is not None and previous.level == 2 and previous.outcome == "retried":
        now = datetime.now(timezone.utc)
        duration = (now - previous.error_at).total_seconds() if previous.error_at else None
        events.append(recovery_event(
            name, 2, "resolved", previous.code, at=now, error_at=previous.error_at, duration_s=duration,
        ))
    return events


def track_recovery(name: str, action: Callable[..., Any]) -> Callable[..., Any]:
    """
    Envuelve la función de un nodo para registrar sus éxitos después de una recuperación.

    Solo envuelve funciones: las revisiones (`HumanReview`) registran sus decisiones y los
    subgrafos compilados, los eventos de sus propios nodos. `functools.wraps` conserva la firma,
    así que LangGraph le sigue pasando `config` al nodo que lo pide.
    """
    if not inspect.isfunction(action):
        return action

    if inspect.iscoroutinefunction(action):
        @functools.wraps(action)
        async def async_node(state: Mapping[str, Any], *args: Any, **kwargs: Any) -> Any:
            result = await action(state, *args, **kwargs)
            return with_events(result, success_events(name, state)) if _succeeded(name, result) else result

        return async_node

    @functools.wraps(action)
    def sync_node(state: Mapping[str, Any], *args: Any, **kwargs: Any) -> Any:
        result = action(state, *args, **kwargs)
        return with_events(result, success_events(name, state)) if _succeeded(name, result) else result

    return sync_node


def add_error_edges(graph: StateGraph, node: str, next_node: str) -> None:
    """Arista de salida de `node` con el router de escalamiento (camino 1 de D9)."""
    graph.add_conditional_edges(node, make_error_router(node, next_node), error_destinations(node, next_node))


def add_error_review(
    graph: StateGraph,
    node: str,
    options: Sequence[OptionHandler[ErrorContract]] = (),
    presenters: Optional[Mapping[str, Presenter]] = None,
) -> ErrorReview:
    """Agrega `ErrorReview[node]`, con sus destinos declarados para el diagrama del grafo."""
    review = ErrorReview(node, options=options, presenters=presenters)
    graph.add_node(review.node_name, review, destinations=review.destinations())
    return review
