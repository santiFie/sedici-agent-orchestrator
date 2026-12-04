"""
Cableado del manejo de errores en los subgrafos (D8, D11, D20, D27).

Tres helpers para que los subgrafos no repitan la configuración que ya declara
el registro de perfiles:

  - `add_node`:          agrega un nodo con su `RetryPolicy` y, si es una hoja
                         que sabe clasificar, el `error_handler` (D27).
  - `add_error_edges`:   arista de salida con el router de escalamiento: sigue a
                         `next_node`, va al agente o a la revisión, o corta a END.
  - `add_error_review`:  agrega el `ErrorReview[<nodo>]` de un nodo con revisión (D20).

`set_node_defaults` no se usa: cada nodo tiene su propia política según su perfil,
y los valores por defecto no se heredan en los subgrafos (§7).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence

from langgraph.graph import StateGraph

from core.errors.contract import ErrorContract
from core.errors.escalation import error_destinations, make_error_router
from core.errors.profiles import node_options
from core.errors.review import ErrorReview, OptionHandler, Presenter


def add_node(graph: StateGraph, name: str, action: Callable[..., Any], **kwargs: Any) -> None:
    """`graph.add_node` con el manejo de errores del perfil de `name`."""
    graph.add_node(name, action, **node_options(name), **kwargs)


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
