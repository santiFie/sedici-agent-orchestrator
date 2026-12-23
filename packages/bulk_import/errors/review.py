"""
Revisión humana: base común de todos los HITL (D13, D14, D20, D21, D26).

`HumanReview[T]` es un *Template Method*: lee del estado el tema de revisión
(`T`), arma el `HitlRequest`, pregunta con `ask_human`, aplica la opción elegida
y va al nodo que corresponde a la intención de esa opción. Es el único lugar
que llama a `ask_human` y resuelve el destino.

Cada HITL define solo:
  - `subject`:  qué se revisa, leído del estado (nunca recalculado, H3).
  - `request`:  cómo se presenta.
  - `handlers`: qué opciones hay y qué hace cada una (`OptionHandler`).
  - `intent`:   a dónde lleva cada opción (`Intent`, D21).

`ErrorReview(node)` es el `HumanReview[ErrorContract]` de los errores (D20): el
tema es `node_errors[node]`, y el texto, las opciones y sus intenciones salen
del catálogo. Los HITL que no atienden un error (`SeparatorRegexReview`,
`ApproveImport`) también derivan de `HumanReview`, pero no del `ErrorContract` (D15).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Callable, Generic, Mapping, Optional, Sequence, TypeVar

from langgraph.graph import END
from langgraph.types import Command

from packages.bulk_import.errors.catalog import ReviewSpec, get_spec
from packages.bulk_import.errors.contract import CATEGORY_LEVEL, ErrorCategory, ErrorContract
from packages.bulk_import.errors.intent import Intent, IntentKind
from packages.bulk_import.errors.profiles import get_profile, phase_of, resolve_intent, review_node_name
from packages.bulk_import.errors.recovery import RecoveryEvent, RecoveryOutcome, recovery_event, with_events
from packages.bulk_import.errors.report import clear_error, escalate, trace_error
from packages.bulk_import.state import PipelineTermination
from packages.bulk_import.utils.hitl import CodeBlock, EvidenceBlock, HitlOption, HitlRequest, KeyValueBlock, ask_human

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Code de la finalización cuando el operador cancela desde un ErrorReview
OPERATOR_ABORTED = "OPERATOR_ABORTED"


# ---------------------------------------------------------------------------
# Opciones
# ---------------------------------------------------------------------------

class OptionHandler(ABC, Generic[T]):
    """
    Una opción de revisión: el `HitlOption` que ve el operador y lo que hace si la elige.

    `apply` devuelve el update del estado. A dónde sigue el flujo no lo decide
    la opción: es la intención que le asigna la revisión (D21).
    """

    option: HitlOption

    def available(self, subject: T, state: Mapping[str, Any]) -> bool:
        """Si la opción se ofrece para este tema (por defecto, siempre)."""
        return True

    def option_for(self, subject: T, state: Mapping[str, Any]) -> HitlOption:
        """
        El `HitlOption` que se muestra para este tema (por defecto, `option`).

        Una opción cuyos campos se validan contra el estado (por ejemplo, contra
        un archivo del workspace) lo sobreescribe y devuelve una copia con sus
        `fields` ligados a ese estado. No modifica la instancia: el nodo de
        revisión es compartido entre ejecuciones.
        """
        return self.option

    @abstractmethod
    def apply(self, subject: T, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        """Update del estado para la opción elegida, con sus `values` ya validados."""


class FunctionOption(OptionHandler[T]):
    """Opción cuyo `apply` es una función: evita una clase por cada opción simple."""

    def __init__(
        self,
        option: HitlOption,
        apply: Callable[[T, dict[str, Any], Mapping[str, Any]], dict[str, Any]],
        available: Optional[Callable[[T, Mapping[str, Any]], bool]] = None,
    ) -> None:
        self.option = option
        self._apply = apply
        self._available = available

    def available(self, subject: T, state: Mapping[str, Any]) -> bool:
        return self._available(subject, state) if self._available else True

    def apply(self, subject: T, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        return self._apply(subject, values, state)


# ---------------------------------------------------------------------------
# Template Method
# ---------------------------------------------------------------------------

class HumanReview(ABC, Generic[T]):
    """Base de todos los HITL. Una instancia es un nodo del grafo."""

    def __init__(self, node_name: str) -> None:
        self.node_name = node_name
        self.__name__ = node_name  # nombre del nodo en trazas y logs

    @abstractmethod
    def subject(self, state: Mapping[str, Any]) -> T:
        """Tema de revisión, leído del estado."""

    @abstractmethod
    def request(self, subject: T, state: Mapping[str, Any], options: list[HitlOption]) -> HitlRequest:
        """Pregunta al operador con las opciones disponibles."""

    @abstractmethod
    def handlers(self, subject: T, state: Mapping[str, Any]) -> Sequence[OptionHandler[T]]:
        """Opciones posibles para este tema."""

    @abstractmethod
    def intent(self, option_id: str, subject: T) -> Intent:
        """Intención de la opción elegida."""

    @abstractmethod
    def resolve(self, intent: Intent, state: Mapping[str, Any]) -> str:
        """Nodo al que lleva la intención."""

    @abstractmethod
    def destinations(self) -> tuple[str, ...]:
        """Nodos a los que puede ir la revisión (para `add_node(..., destinations=...)`)."""

    def _available_handlers(self, subject: T, state: Mapping[str, Any]) -> dict[str, OptionHandler[T]]:
        return {h.option.id: h for h in self.handlers(subject, state) if h.available(subject, state)}

    def build_request(self, state: Mapping[str, Any]) -> HitlRequest:
        """La pregunta que haría el nodo con este estado, sin pausar (para tests y vistas previas)."""
        subject = self.subject(state)
        handlers = self._available_handlers(subject, state)
        return self.request(subject, state, [h.option_for(subject, state) for h in handlers.values()])

    def __call__(self, state: Mapping[str, Any]) -> Command:
        subject = self.subject(state)
        handlers = self._available_handlers(subject, state)
        logger.info("[%s] Pausando para revisión humana.", self.node_name)
        response = ask_human(self.request(subject, state, [h.option_for(subject, state) for h in handlers.values()]))
        update = handlers[response.option_id].apply(subject, response.values, state)
        intent = self.intent(response.option_id, subject)
        goto = self.resolve(intent, state)
        logger.info("[%s] Opción '%s' → %s", self.node_name, response.option_id, goto)
        return Command(update=with_events(update, self.recovery_events(subject, intent, update)), goto=goto)

    def recovery_events(self, subject: T, intent: Intent, update: Mapping[str, Any]) -> list[RecoveryEvent]:
        """Eventos de recuperación de la decisión (D-E). Solo los registran las revisiones de errores."""
        return []


# ---------------------------------------------------------------------------
# Presentadores (D14)
# ---------------------------------------------------------------------------

Presenter = Callable[[ErrorContract, Mapping[str, Any]], list[EvidenceBlock]]


def key_value_presenter(err: ErrorContract, state: Mapping[str, Any]) -> list[EvidenceBlock]:
    """Presentador por defecto: los campos del `context` como pares y el `detail` como texto del servicio."""
    items: dict[str, Any] = {"Code": err.code, "Nodo": err.node}
    for key, value in err.context.items():
        if key == "detail":
            continue
        items[key] = ", ".join(map(str, value)) if isinstance(value, list) else value
    blocks: list[EvidenceBlock] = [
        KeyValueBlock(title="Detalle del error", items={k: v if _is_scalar(v) else str(v) for k, v in items.items()}),
    ]
    if err.context.get("detail"):
        blocks.append(CodeBlock(title="Respuesta del servicio", code=err.context["detail"]))
    return blocks


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


DEFAULT_PRESENTERS: Mapping[str, Presenter] = {"key_value": key_value_presenter}


# ---------------------------------------------------------------------------
# Opciones genéricas de un error
# ---------------------------------------------------------------------------

def _clear(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """Reintentar: se borra el error; el destino lo da la intención del catálogo."""
    return clear_error(err.node)


def _abort(err: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    """Cancelar: finalización `human_abort` con el error como causa (D4)."""
    return {
        **clear_error(err.node),
        "termination": PipelineTermination(
            kind="human_abort",
            code=OPERATOR_ABORTED,
            phase=phase_of(err.node),
            node=review_node_name(err.node),
            message=f"El operador canceló la importación del lote al revisar {err.code} en {err.node}.",
            cause=err,
        ),
    }


def generic_error_options() -> dict[str, OptionHandler[ErrorContract]]:
    """Opciones que se escriben una sola vez para todos los errores (D14)."""
    return {
        "retry": FunctionOption(
            HitlOption(id="retry", label="Reintentar", description="Después de corregir la causa.", intent="primary"),
            _clear,
        ),
        "retry_later": FunctionOption(
            HitlOption(
                id="retry_later", label="Reintentar más tarde",
                description="Cuando el servicio vuelva a responder.", intent="primary",
            ),
            _clear,
        ),
        "abort": FunctionOption(
            HitlOption(id="abort", label="Cancelar la importación del lote", intent="destructive"),
            _abort,
        ),
    }


# ---------------------------------------------------------------------------
# ErrorReview[<nodo>]
# ---------------------------------------------------------------------------

_ESCALATION_REASON = {
    ErrorCategory.TRANSIENT: "retries_exhausted",
    ErrorCategory.AGENT_RECOVERABLE: "agent_exhausted",
}


def _decision_outcome(intent: Intent, update: Mapping[str, Any]) -> RecoveryOutcome:
    """Resultado de una decisión del operador, según su intención y la finalización que dejó."""
    if intent.kind in (IntentKind.RETRY, IntentKind.RESUME_AT):
        return "retried"
    if intent.kind is IntentKind.CONTINUE:
        return "continued"
    termination = update.get("termination")
    return "empty_batch" if termination and termination["kind"] == "empty_batch" else "aborted"


class ErrorReview(HumanReview[ErrorContract]):
    """
    Revisión humana del error abierto de un nodo (D13, D20).

    Atiende solo `node_errors[node]`, que fija al construirse. Si el error llega
    por debajo de `human_recoverable` (agente agotado, transitorio agotado), lo
    escala al entrar: el router no puede escribir el estado (nota de F2).
    """

    def __init__(
        self,
        node: str,
        options: Sequence[OptionHandler[ErrorContract]] = (),
        presenters: Optional[Mapping[str, Presenter]] = None,
    ) -> None:
        super().__init__(review_node_name(node))
        self.node = node
        self._options = {**generic_error_options(), **{handler.option.id: handler for handler in options}}
        self._presenters = {**DEFAULT_PRESENTERS, **(presenters or {})}

    def subject(self, state: Mapping[str, Any]) -> ErrorContract:
        err = (state.get("node_errors") or {}).get(self.node)
        if err is None:
            raise KeyError(f"{self.node_name} no tiene un error abierto de '{self.node}' para revisar.")
        if CATEGORY_LEVEL[err.category] < CATEGORY_LEVEL[ErrorCategory.HUMAN_RECOVERABLE]:
            err = escalate(err, ErrorCategory.HUMAN_RECOVERABLE, by=self.node_name, reason=_ESCALATION_REASON[err.category])
        trace_error(err)
        return err

    def _review(self, err: ErrorContract) -> ReviewSpec:
        review = get_spec(err.code).review
        if review is None:
            raise ValueError(f"El code '{err.code}' no define cómo se revisa (ReviewSpec).")
        return review

    def handlers(self, subject: ErrorContract, state: Mapping[str, Any]) -> list[OptionHandler[ErrorContract]]:
        handlers = []
        for option_id in self._review(subject).options:
            if option_id not in self._options:
                raise KeyError(f"{self.node_name} no tiene un OptionHandler para la opción '{option_id}'.")
            handlers.append(self._options[option_id])
        return handlers

    def request(self, subject: ErrorContract, state: Mapping[str, Any], options: list[HitlOption]) -> HitlRequest:
        review = self._review(subject)
        presenter = self._presenters.get(review.presenter, key_value_presenter)
        return HitlRequest(
            kind="error_review",
            node=self.node_name,
            title=review.title,
            summary=subject.message,
            severity=review.severity,
            evidence=presenter(subject, state),
            options=options,
        )

    def intent(self, option_id: str, subject: ErrorContract) -> Intent:
        return self._review(subject).options[option_id]

    def recovery_events(
        self, subject: ErrorContract, intent: Intent, update: Mapping[str, Any],
    ) -> list[RecoveryEvent]:
        """La decisión del operador sobre el error, en el nivel 2."""
        return [recovery_event(
            self.node, 2, _decision_outcome(intent, update), subject.code, error_at=subject.occurred_at,
        )]

    def resolve(self, intent: Intent, state: Mapping[str, Any]) -> str:
        return resolve_intent(self.node, intent)

    def destinations(self) -> tuple[str, ...]:
        profile = get_profile(self.node)
        return tuple(dict.fromkeys([self.node, *profile.resume_points.values(), END]))
