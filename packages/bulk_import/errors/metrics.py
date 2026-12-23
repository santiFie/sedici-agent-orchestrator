"""
Métricas de recuperación de la §4.11, calculadas sobre los `RecoveryEvent` de un lote (D-E).

Son funciones puras: `FinalizePipeline` las usa para `runs/<lote>/error_metrics.json`, y
`scripts/error_metrics_report.py` las agrega entre lotes. No dependen de LangSmith.

Qué cuenta como una ocurrencia de error (el denominador):
  - `reported` y `fatal`: un error que un nodo reportó (`report()`);
  - nivel 0 `resolved` y `quarantined`: una falla que el nivel 0 absorbió o aisló sin reportarla.

`escalated`, las decisiones del operador, el `resolved` del nivel 2 y el `unresolved` de
`FinalizePipeline` son pasos de una ocurrencia que ya se contó.

Limitaciones conocidas:
  - El nivel 0 `resolved` de la `RetryPolicy` no tiene code: LangGraph no expone la excepción
    absorbida. Se agrupa como `(sin code)`.
  - Hoy no hay agente de N1 (D16/D17): la resolución del nivel 1 es siempre 0.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import mean
from typing import Any, Iterable, Optional

from packages.bulk_import.errors.recovery import RecoveryEvent

NO_CODE = "(sin code)"

# Decisiones del operador en un ErrorReview
DECISIONS = frozenset({"retried", "continued", "aborted", "empty_batch"})

LEVELS = ("0", "1", "2")


def is_occurrence(event: RecoveryEvent) -> bool:
    """True si el evento abre una ocurrencia de error (ver el docstring del módulo)."""
    if event.outcome in ("reported", "fatal"):
        return True
    return event.level == 0 and event.outcome in ("resolved", "quarantined")


def coverage(events: Iterable[RecoveryEvent]) -> dict[str, dict[str, Any]]:
    """
    Cobertura por code: ocurrencias, cuántas resolvió cada nivel y en qué terminaron las demás.

    `resolution_rate` es la fracción de las ocurrencias del code que resolvió cada nivel.
    """
    rows: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "occurrences": 0,
        "resolved": {level: 0 for level in LEVELS},
        "outcomes": Counter(),
    })
    for event in events:
        row = rows[event.code or NO_CODE]
        if is_occurrence(event):
            row["occurrences"] += 1
        if event.outcome == "resolved":
            row["resolved"][str(event.level)] += 1
        elif event.outcome != "reported":
            row["outcomes"][event.outcome] += 1

    result = {}
    for code, row in sorted(rows.items()):
        occurrences = row["occurrences"]
        result[code] = {
            "occurrences": occurrences,
            "resolved": row["resolved"],
            "resolution_rate": {
                level: _ratio(count, occurrences) for level, count in row["resolved"].items()
            },
            "outcomes": dict(sorted(row["outcomes"].items())),
        }
    return result


def summarize(events: Iterable[RecoveryEvent]) -> dict[str, Any]:
    """
    Resumen del lote:
      - `occurrences`: ocurrencias de error;
      - `hitl_escalation_rate`: fracción de ocurrencias que llegaron a un operador;
      - `human_interventions`: decisiones del operador en un `ErrorReview` (los HITL que no
        atienden un error, como `ApproveImport`, no cuentan);
      - `mean_recovery_time_s`: tiempo medio desde el error hasta el éxito tras la revisión;
      - `transient_absorbed_rate`: fracción de las fallas que llegaron al nivel 0 que se
        absorbieron ahí (las demás escalaron o fueron a la cuarentena después de reintentar);
      - `agent_resolutions`: resoluciones del nivel 1 (hoy 0: no hay agente de N1);
      - `coverage`: ver `coverage`.
    """
    events = list(events)
    occurrences = sum(1 for event in events if is_occurrence(event))
    reached_human = sum(1 for event in events if event.level == 2 and event.outcome == "reported")
    decisions = sum(1 for event in events if event.level == 2 and event.outcome in DECISIONS)
    durations = [
        event.duration_s for event in events
        if event.level == 2 and event.outcome == "resolved" and event.duration_s is not None
    ]
    absorbed = sum(1 for event in events if event.level == 0 and event.outcome == "resolved")
    not_absorbed = sum(
        1 for event in events
        if event.level == 0 and (
            event.outcome == "escalated" or (event.outcome == "quarantined" and (event.attempts or 1) > 1)
        )
    )
    return {
        "occurrences": occurrences,
        "hitl_escalation_rate": _ratio(reached_human, occurrences),
        "human_interventions": decisions,
        "mean_recovery_time_s": round(mean(durations), 3) if durations else None,
        "transient_absorbed_rate": _ratio(absorbed, absorbed + not_absorbed),
        "agent_resolutions": sum(1 for event in events if event.level == 1 and event.outcome == "resolved"),
        "coverage": coverage(events),
    }


def _ratio(part: int, total: int) -> Optional[float]:
    return round(part / total, 4) if total else None
