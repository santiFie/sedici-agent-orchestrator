"""
`error_handler` genérico de LangGraph 1.2 (D8, D12, D30).

LangGraph lo llama cuando un nodo lanzó una excepción y la `RetryPolicy` ya se
agotó (o no aplicaba). Traduce el `langgraph.errors.NodeError` a un
`ErrorContract` con el clasificador del perfil del nodo, lo registra con
`report` y decide el destino con el router de escalamiento.

Reglas:
  - Una excepción que el clasificador no reconoce se relanza: la ejecución
    falla (D7, nivel 3).
  - Un `transient` que llega acá ya agotó sus reintentos: sube a
    `human_recoverable` (D30).
  - Siempre devuelve `Command(goto=...)`; sin `goto` LangGraph termina el flujo.
  - Es trivial a propósito: si el handler falla, falla la ejecución (§7).
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from langgraph.errors import NodeError
from langgraph.graph import END
from langgraph.types import Command

from core.errors.contract import ErrorCategory
from core.errors.escalation import escalation_target
from core.errors.profiles import get_profile
from core.errors.report import build_error, escalate, report

logger = logging.getLogger(__name__)


def error_handler(state: Mapping[str, Any], error: NodeError) -> Command:
    """Excepción de un nodo → `ErrorContract` registrado + destino del escalamiento."""
    profile = get_profile(error.node)
    classification = profile.classifier(error.error, state) if profile.classifier else None
    if classification is None:
        raise error.error

    err = build_error(classification.code, error.node, classification.message, **classification.context)
    if err.category is ErrorCategory.TRANSIENT:
        err = escalate(err, ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted")

    goto = END if err.is_terminal else escalation_target(err, state)
    logger.warning(
        "[error_handler] %s: %s (%s) → %s", error.node, err.code, err.category.value, goto,
    )
    return Command(update=report(err), goto=goto)
