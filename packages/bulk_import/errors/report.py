"""
Construcción y registro de errores con el `ErrorContract` (D3, D4, D6, D10).

Los nodos solo usan tres funciones:
  - `build_error(code, node, message, **context)`: arma el contrato. La categoría
    sale del catálogo y el `context` se valida contra el modelo del code.
  - `report(err)`: el update del estado que registra el error. Un error terminal
    va a `termination`; el resto queda abierto en `node_errors[node]`.
  - `clear_error(node)`: el update que borra el error abierto de un nodo.

`escalate` y `add_context` los usan los niveles que atienden un error (el
`error_handler`, el agente de N1, el gate). `merge_node_errors` es el reducer de
`State.node_errors`.
"""

from __future__ import annotations

from typing import Any, Mapping

from langsmith.run_helpers import get_current_run_tree

from packages.bulk_import.errors.catalog import get_spec
from packages.bulk_import.errors.contract import (  # noqa: F401 (merge_node_errors se reexporta)
    CATEGORY_LEVEL,
    ErrorCategory,
    ErrorContract,
    Escalation,
    merge_node_errors,
)
from packages.bulk_import.errors.profiles import phase_of
from packages.bulk_import.errors.recovery import RecoveryEvent, recovery_event
from packages.bulk_import.state import PipelineTermination


def _validate_context(code: str, context: Mapping[str, Any]) -> dict[str, Any]:
    """Valida el `context` contra el modelo del code y deja solo los campos con valor."""
    model = get_spec(code).context_model
    return model.model_validate(dict(context)).model_dump(mode="json", exclude_defaults=True)


def build_error(code: str, node: str, message: str, **context: Any) -> ErrorContract:
    """
    Arma un `ErrorContract` a partir de un code del catálogo.

    Raises:
        ValueError: si el code no está en el catálogo.
        pydantic.ValidationError: si el `context` no respeta el modelo del code.
    """
    spec = get_spec(code)
    return ErrorContract(
        node=node,
        code=code,
        category=spec.category,
        message=message,
        context=_validate_context(code, context),
    )


def add_context(err: ErrorContract, **extra: Any) -> ErrorContract:
    """
    Suma información al `context` de un error (regla 3 de P3: solo agregar).

    Raises:
        ValueError: si se intenta cambiar un campo que ya tiene valor.
    """
    changed = [key for key, value in extra.items() if key in err.context and err.context[key] != value]
    if changed:
        raise ValueError(f"El context de '{err.code}' no se puede sobrescribir: {', '.join(changed)}.")
    context = _validate_context(err.code, {**err.context, **extra})
    return err.model_copy(update={"context": context})


def escalate(
    err: ErrorContract,
    to: ErrorCategory,
    by: str,
    reason: str,
    **extra: Any,
) -> ErrorContract:
    """
    Sube un error de nivel y registra el paso en `escalations` (D10).

    Raises:
        ValueError: si el nivel nuevo no es mayor que el actual (el escalamiento es monótono).
    """
    if CATEGORY_LEVEL[to] <= CATEGORY_LEVEL[err.category]:
        raise ValueError(
            f"Escalamiento inválido de '{err.code}': {err.category.value} → {to.value}."
        )
    if extra:
        err = add_context(err, **extra)
    step = Escalation(from_category=err.category, to_category=to, by=by, reason=reason)
    return err.model_copy(update={"category": to, "escalations": (*err.escalations, step)})


def termination_from_error(err: ErrorContract) -> PipelineTermination:
    """
    Finalización fatal causada por un error terminal (D4). Conserva el code del error.

    Raises:
        ValueError: si el error no es terminal (fatal o unresolved).
    """
    if not err.is_terminal:
        raise ValueError(f"El error '{err.code}' ({err.category.value}) no es terminal.")
    return PipelineTermination(
        kind="fatal",
        code=err.code,
        phase=phase_of(err.node),
        node=err.node,
        message=err.message,
        cause=err,
    )


def close_unresolved(err: ErrorContract, by: str) -> PipelineTermination:
    """Cierra como `unresolved` un error que llegó abierto al final de su fase (D2, D4)."""
    return termination_from_error(
        escalate(err, ErrorCategory.UNRESOLVED, by=by, reason="phase_ended_open")
    )


def trace_error(err: ErrorContract) -> None:
    """
    Etiqueta la traza actual de LangSmith con el code y la categoría del error (D17).

    Las métricas de la tesis se filtran por estas etiquetas y se derivan de
    `escalations`. Fuera de una traza (tests, modo paso a paso) no hace nada.
    """
    run = get_current_run_tree()
    if run is None:
        return
    run.add_tags([f"error:{err.code}", f"error_category:{err.category.value}"])
    run.add_metadata({
        "error_node": err.node,
        "error_code": err.code,
        "error_category": err.category.value,
        "error_escalations": [step.model_dump(mode="json") for step in err.escalations],
    })


def report(err: ErrorContract) -> dict[str, Any]:
    """
    Update del estado que registra un error.

    - Terminal (`fatal`/`unresolved`) → `termination`, que el gate de la fase lee.
    - Cualquier otro → `node_errors[err.node]`: queda abierto hasta que se resuelva.

    También etiqueta la traza de LangSmith del nodo que reporta (D17) y registra el
    `RecoveryEvent` del error (D-E).
    """
    trace_error(err)
    events = [reported_event(err)]
    if err.is_terminal:
        return {"termination": termination_from_error(err), "recovery_events": events}
    return {"node_errors": {err.node: err}, "recovery_events": events}


# Nivel que atiende un error abierto, según su categoría (§4.1)
_HANDLING_LEVEL = {
    ErrorCategory.TRANSIENT: 0,
    ErrorCategory.AGENT_RECOVERABLE: 1,
    ErrorCategory.HUMAN_RECOVERABLE: 2,
}


def reported_event(err: ErrorContract) -> RecoveryEvent:
    """Evento de un error recién reportado: `fatal`/`unresolved` (nivel 3) o `reported` con su nivel."""
    if err.is_terminal:
        return recovery_event(err.node, 3, err.category.value, err.code)
    return recovery_event(err.node, _HANDLING_LEVEL[err.category], "reported", err.code)


def clear_error(node: str) -> dict[str, Any]:
    """Update del estado que borra el error abierto de un nodo."""
    return {"node_errors": {node: None}}
