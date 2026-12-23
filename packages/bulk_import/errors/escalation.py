"""
Router de escalamiento (D9, D10): a dónde va el flujo cuando un nodo deja un error.

Es el único punto de evaluación de los dos caminos de entrada: lo usa el
`error_handler` (excepción) y la arista condicional que sale de cada nodo
(condición de dominio con `report`).

Destinos, según la categoría del error y el perfil del nodo:
  - `agent_recoverable`, con agente y presupuesto → el agente de N1.
  - `agent_recoverable` agotado, `human_recoverable` o `transient` (que solo
    llega abierto si agotó sus reintentos, D30) → `ErrorReview[<nodo>]`, si el
    nodo tiene revisión y el code la define.
  - Sin destino → END del subgrafo: el error queda abierto y el gate de la fase
    lo cierra como `unresolved` (D4).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from langgraph.graph import END

from packages.bulk_import.errors.catalog import get_spec
from packages.bulk_import.errors.contract import ErrorCategory, ErrorContract
from packages.bulk_import.errors.profiles import get_profile, review_node_name

# Campo del estado con los intentos de N1 por nodo (reemplazó a `dedup_retry_count`, D10)
RECOVERY_ATTEMPTS_KEY = "recovery_attempts"


def recovery_attempts(state: Mapping[str, Any], node: str) -> int:
    """Intentos del agente de N1 ya usados para el error de `node`."""
    return (state.get(RECOVERY_ATTEMPTS_KEY) or {}).get(node, 0)


def count_recovery_attempt(state: Mapping[str, Any], node: str) -> dict[str, Any]:
    """Update que suma un intento de N1 para el error de `node` (lo llama el agente al correr)."""
    attempts = dict(state.get(RECOVERY_ATTEMPTS_KEY) or {})
    attempts[node] = attempts.get(node, 0) + 1
    return {RECOVERY_ATTEMPTS_KEY: attempts}


def escalation_target(err: ErrorContract, state: Mapping[str, Any]) -> str:
    """Siguiente nodo para un error abierto de `err.node`."""
    if err.is_terminal:
        return END

    profile = get_profile(err.node)
    if (
        err.category is ErrorCategory.AGENT_RECOVERABLE
        and profile.agent is not None
        and recovery_attempts(state, err.node) < profile.agent_budget
    ):
        return profile.agent

    if profile.review and get_spec(err.code).review is not None:
        return review_node_name(err.node)
    return END


def make_error_router(node: str, next_node: str) -> Callable[[Mapping[str, Any]], str]:
    """
    Router de la arista que sale de `node` (camino 1 de D9).

    - Hay una finalización → END (el gate de la fase la lee).
    - `node` dejó un error abierto → `escalation_target`.
    - Sin error → `next_node`.
    """
    def route(state: Mapping[str, Any]) -> str:
        if state.get("termination"):
            return END
        err = (state.get("node_errors") or {}).get(node)
        if not err:
            return next_node
        return escalation_target(err, state)

    route.__name__ = f"route_on_error_{node}"
    return route


def error_destinations(node: str, next_node: str) -> list[str]:
    """Destinos posibles de `make_error_router(node, next_node)`, para el `path_map` de la arista."""
    profile = get_profile(node)
    destinations = [next_node]
    if profile.agent is not None:
        destinations.append(profile.agent)
    if profile.review:
        destinations.append(review_node_name(node))
    destinations.append(END)
    return destinations
