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
  - Conserva la excepción manejada (`_keep_alive`), por un bug de LangGraph
    que se explica abajo.

Bug de LangGraph (1.2.24 y `main` a diciembre de 2026): el `PregelRunner`
recuerda las excepciones que ya mandó al `error_handler` por `id(exc)`, no por
el objeto, y no relanza ninguna excepción cuyo id esté en ese conjunto. Si la
excepción manejada se libera, un `GraphInterrupt` posterior del mismo subgrafo
puede ocupar su dirección de memoria y heredar su id. LangGraph guarda el
`interrupt` pero no pausa: el subgrafo sigue y la revisión humana
(`ErrorReview[<nodo>]`) se pierde. Mientras la excepción siga viva su id no se
puede reutilizar. Ver §10.4 de
docs/manejo_errores/analisis_errores_deduplicador_csv_reales.md.
"""

from __future__ import annotations

import collections
import logging
from typing import Any, Deque, Mapping

from langgraph.errors import NodeError
from langgraph.graph import END
from langgraph.types import Command

from packages.bulk_import.errors.contract import ErrorCategory
from packages.bulk_import.errors.escalation import escalation_target
from packages.bulk_import.errors.profiles import get_profile
from packages.bulk_import.errors.recovery import recovery_event
from packages.bulk_import.errors.report import build_error, escalate, report

logger = logging.getLogger(__name__)

# Excepciones ya manejadas que se mantienen vivas para que LangGraph no confunda su id con el
# de un `GraphInterrupt` posterior (ver el docstring del módulo). El runner del subgrafo guarda
# los ids mientras dura la ejecución; un tope generoso cubre todos los errores manejados de una
# ejecución sin crecer sin límite en un servidor que corre muchas.
_KEEP_ALIVE_MAX = 1024
_keep_alive: Deque[BaseException] = collections.deque(maxlen=_KEEP_ALIVE_MAX)


def _retain(exc: BaseException) -> None:
    """
    Mantiene viva `exc` sin retener sus frames.

    Se borra el traceback: el error ya quedó traducido a un `ErrorContract`, y los frames
    pueden tener datos grandes (DataFrames, respuestas HTTP).
    """
    exc.__traceback__ = None
    _keep_alive.append(exc)


def error_handler(state: Mapping[str, Any], error: NodeError) -> Command:
    """Excepción de un nodo → `ErrorContract` registrado + destino del escalamiento."""
    profile = get_profile(error.node)
    classification = profile.classifier(error.error, state) if profile.classifier else None
    if classification is None:
        raise error.error
    _retain(error.error)

    err = build_error(classification.code, error.node, classification.message, **classification.context)
    events = []
    if err.category is ErrorCategory.TRANSIENT:
        # El nivel 0 (la RetryPolicy) no alcanzó: queda registrado antes del evento de `report`
        events.append(recovery_event(error.node, 0, "escalated", err.code))
        err = escalate(err, ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted")

    goto = END if err.is_terminal else escalation_target(err, state)
    logger.warning(
        "[error_handler] %s: %s (%s) → %s", error.node, err.code, err.category.value, goto,
    )
    update = report(err)
    return Command(update={**update, "recovery_events": [*events, *update["recovery_events"]]}, goto=goto)
