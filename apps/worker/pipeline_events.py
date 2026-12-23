"""
Traducción del stream del grafo a eventos de un run (decisión D12).

Funciones puras, sin `packages.bulk_import` ni base de datos: las usa `pipeline_runner` y se
prueban con chunks armados a mano.

El worker recorre `graph.astream(..., stream_mode=["updates", "tasks"], subgraphs=True)`:

- `tasks` avisa cuándo empieza y termina cada nodo (también dentro de subgrafos).
  Al terminar un nodo se emite un evento `progress` con nodo, fase, duración,
  paso `n/16` (si el nodo está en `PIPELINE_STEPS`) y su `node_errors`.
  **Nunca** se guarda el estado del grafo en el evento.
- `updates` con la clave `__interrupt__` en el namespace raíz avisa que el
  grafo se pausó en un HITL (N1, ver docs/platform/importaciones.md).

Errores y recuperación (spec 015):

- El `node_error` del `progress` es `{code, category, message}` del `ErrorContract`,
  nunca su repr ni su `context`.
- Cuando un nodo lanza una excepción y su `error_handler` la traduce, LangGraph
  corre el handler como otra tarea, `__error_handler__<nodo>`, que es la que trae
  el error y los pasos de recuperación. Se informa como el fin de `<nodo>`.
- Cada tarea puede dejar `recovery_events`: se emiten como eventos `recovery`,
  sin los `reported` (ya están en el `progress`), agrupados por nivel, resultado
  y code y sin repetir ids en el tramo.

`SegmentTracker` junta esas reglas: recibe los chunks de `tasks` y devuelve los
eventos a persistir. El runner solo los guarda. Este módulo no importa `packages.bulk_import`
(D2): lee los modelos del pipeline por *duck typing* (`model_dump`).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from packages.platform.runs.models import RunEventType

# Etiqueta de cada subgrafo de packages/bulk_import/graph.py (la fase de un nodo).
PHASE_LABELS = {
    "IngestSubgraph": "Ingesta",
    "CrosswalkDedupSubgraph": "Crosswalk y deduplicación",
    "EnrichmentSubgraph": "Enriquecimiento",
    "ExportSubgraph": "Exportación",
}
ROOT_PHASE = "Pipeline"

# Tope de logs que se copian a run_events por tramo, para que un nodo ruidoso
# no llene la tabla.
MAX_LOG_EVENTS_PER_SEGMENT = 200
MAX_LOG_LENGTH = 2000


def is_leaf_node(name: str) -> bool:
    """Los subgrafos también aparecen como tareas: se informan sus nodos, no el subgrafo."""
    return not name.endswith("Subgraph") and not name.startswith("__")


def phase_of(namespace: Sequence[str]) -> str:
    """Fase de un nodo según su namespace, ej. ('CrosswalkDedupSubgraph:<id>', 'EnrichmentSubgraph:<id>')."""
    for part in reversed(namespace):
        label = PHASE_LABELS.get(part.split(":", 1)[0])
        if label:
            return label
    return ROOT_PHASE


def progress_payload(
    *,
    name: str,
    namespace: Sequence[str],
    duration_ms: int,
    result: Any,
    step_names: Sequence[str],
) -> dict[str, Any]:
    """
    Evento `progress` de un nodo terminado.

    `step`/`total` alimentan la barra de progreso de la web. Los nodos que no
    están en `PIPELINE_STEPS` (HITL, ingesta) se informan con `step = None`.
    """
    step = step_names.index(name) + 1 if name in step_names else None
    node_errors = result.get("node_errors") if isinstance(result, dict) else None
    node_error = node_errors.get(name) if isinstance(node_errors, dict) else None
    phase = phase_of(namespace)
    payload: dict[str, Any] = {
        "step": step,
        "total": len(step_names),
        "node": name,
        "phase": phase,
        "duration_ms": duration_ms,
        "message": f"{phase} · {name}",
    }
    summary = error_summary(node_error)
    if summary:
        payload["node_error"] = summary
    return payload


def _as_dict(value: Any) -> dict[str, Any]:
    """Un modelo pydantic del pipeline (sin importarlo) o un dict, como dict JSON."""
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    return dump(mode="json") if callable(dump) else {}


def error_summary(err: Any) -> dict[str, Any] | None:
    """
    `{code, category, message}` de un `ErrorContract` para un evento (FR-006).

    No copia `context` ni `escalations` (pueden traer rutas y respuestas largas, D12.2).
    Un error al que le falta algún campo se muestra con los que tiene. Un string
    (estado de antes del contrato de errores) se toma como el mensaje.
    """
    if not err:
        return None
    data = {"message": err} if isinstance(err, str) else _as_dict(err)
    summary = {key: data[key] for key in ("code", "category", "message") if data.get(key) is not None}
    if isinstance(summary.get("message"), str):
        summary["message"] = summary["message"][:MAX_LOG_LENGTH]
    return summary or None


def root_interrupts(namespace: Sequence[str], chunk: dict[str, Any]) -> list[Any]:
    """
    Interrupts de un chunk `updates`, solo si viene del grafo raíz.

    El mismo interrupt llega dos veces (desde el subgrafo y propagado a la
    raíz, con el mismo id); tomar solo el raíz evita contarlo doble.
    """
    if namespace or "__interrupt__" not in chunk:
        return []
    return list(chunk["__interrupt__"])


def leaf_interrupt_ids(snapshot: Any) -> list[str]:
    """
    Ids de los interrupts realmente activos en los nodos/subgrafos hoja de un snapshot.

    A diferencia de `snapshot.interrupts` (que en el grafo raíz puede seguir
    mostrando un interrupt viejo de un subgrafo tras una falla posterior, ver N1),
    recorrer `tasks` bajando por `task.state` devuelve solo los interrupts que
    siguen pausados en el último checkpoint real del subgrafo.
    """
    if snapshot is None:
        return []
    ids: list[str] = []
    for task in getattr(snapshot, "tasks", ()) or ():
        sub_state = getattr(task, "state", None)
        if sub_state is not None:
            ids.extend(leaf_interrupt_ids(sub_state))
        else:
            for item in getattr(task, "interrupts", ()) or ():
                iid = getattr(item, "id", None)
                if iid:
                    ids.append(iid)
    return list(dict.fromkeys(ids))


class RunLogCollector(logging.Handler):
    """
    Junta los logs `WARNING` o más de `packages.bulk_import` mientras corre un tramo (D12.3).

    Los nodos síncronos corren en un thread pool, así que el handler solo
    acumula (con lock); el runner los vuelca a `run_events` desde el event loop.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self.dropped = 0
        self._emitted = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - un log mal formado no debe romper el run
            message = str(record.msg)
        with self._lock:
            if self._emitted >= MAX_LOG_EVENTS_PER_SEGMENT:
                self.dropped += 1
                return
            self._emitted += 1
            self._pending.append(
                {"level": record.levelname, "logger": record.name, "message": message[:MAX_LOG_LENGTH]}
            )

    def drain(self) -> list[dict[str, Any]]:
        with self._lock:
            pending, self._pending = self._pending, []
        return pending


# ---------------------------------------------------------------------------
# Eventos de recuperación (spec 015)
# ---------------------------------------------------------------------------

# Nombre de la tarea con la que LangGraph ejecuta el `error_handler` de un nodo
ERROR_HANDLER_PREFIX = "__error_handler__"

# Niveles de `packages/bulk_import/errors/recovery.py`
RECOVERY_LEVEL_LABELS = {
    0: "Reintento automático",
    1: "Agente de recuperación",
    2: "Operador",
    3: "Fatal / sin resolver",
}

# Resultados de `packages/bulk_import/errors/recovery.py` (`RecoveryOutcome`)
RECOVERY_OUTCOME_LABELS = {
    "reported": "reportado",
    "resolved": "resuelto",
    "escalated": "escaló",
    "quarantined": "a cuarentena",
    "retried": "reintentó",
    "continued": "siguió sin repetir el nodo",
    "aborted": "canceló el lote",
    "empty_batch": "confirmó el lote vacío",
    "fatal": "fatal",
    "unresolved": "sin resolver",
}

NO_CODE_LABEL = "sin código"


def handled_node(name: str) -> str | None:
    """Nodo original de una tarea `__error_handler__<nodo>`, o None si no es un handler."""
    if name.startswith(ERROR_HANDLER_PREFIX) and len(name) > len(ERROR_HANDLER_PREFIX):
        return name[len(ERROR_HANDLER_PREFIX):]
    return None


def _max(values: list[Any]) -> Any:
    present = [value for value in values if value is not None]
    return max(present) if present else None


def recovery_message(node: str, level: Any, outcome: str, code: str | None, count: int) -> str:
    """Texto de un evento `recovery` para la bitácora."""
    level_label = RECOVERY_LEVEL_LABELS.get(level, f"Nivel {level}")
    outcome_label = RECOVERY_OUTCOME_LABELS.get(outcome, outcome)
    quantity = f"{count} " if count > 1 else ""
    return f"{node} · {level_label} · {quantity}{outcome_label} ({code or NO_CODE_LABEL})"


def recovery_payloads(result: Any, *, namespace: Sequence[str], seen_ids: set[str]) -> list[dict[str, Any]]:
    """
    Eventos `recovery` de los pasos de recuperación que dejó una tarea (FR-007, FR-008).

    - Saltea los ids que ya están en `seen_ids` y agrega los nuevos.
    - Descarta `reported`: el error abierto ya está en el `progress` del nodo.
    - Agrupa por (nodo, nivel, resultado, code); `attempts` y `duration_s` son el
      máximo del grupo (el peor caso).
    """
    events = result.get("recovery_events") if isinstance(result, dict) else None
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for raw in events or []:
        event = _as_dict(raw)
        event_id = event.get("id")
        if event_id:
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)
        if event.get("outcome") == "reported":
            continue
        key = (event.get("node"), event.get("level"), event.get("outcome"), event.get("code"))
        groups.setdefault(key, []).append(event)

    phase = phase_of(namespace)
    payloads = []
    for (node, level, outcome, code), items in groups.items():
        count = len(items)
        payloads.append({
            "node": node,
            "phase": phase,
            "level": level,
            "outcome": outcome,
            "code": code,
            "count": count,
            "attempts": _max([item.get("attempts") for item in items]),
            "duration_s": _max([item.get("duration_s") for item in items]),
            "message": recovery_message(node, level, outcome, code, count),
        })
    return payloads


RunEvent = tuple[RunEventType, dict[str, Any]]


class SegmentTracker:
    """
    Decide qué eventos genera cada tarea del stream `tasks` de un tramo (hallazgo D2).

    No toca la base: `pipeline_runner` le pasa los chunks y persiste lo que devuelve.
    Reglas:

      - nodo hoja que termina con `error` → sin eventos; queda como `failed_node`
        hasta que su `error_handler` termine bien;
      - `__error_handler__<nodo>` que termina bien → `progress` de `<nodo>` (con la
        duración desde que empezó `<nodo>`) y sus `recovery`;
      - `__error_handler__<nodo>` que termina con error → sin eventos (la excepción escapa);
      - nodo hoja que termina bien sin pausarse → `progress` y sus `recovery`;
      - subgrafos y demás tareas internas → sin eventos.

    Los `recovery` no repiten ids en el tramo y tienen un tope; lo que excede se
    informa al cerrar el tramo (`closing_events`).
    """

    def __init__(
        self,
        step_names: Sequence[str],
        *,
        clock: Callable[[], float] = time.monotonic,
        max_recovery_events: int = MAX_LOG_EVENTS_PER_SEGMENT,
    ) -> None:
        self._step_names = step_names
        self._clock = clock
        self._max_recovery = max_recovery_events
        self._started: dict[str, float] = {}   # id de tarea → inicio
        self._failing: dict[str, float] = {}   # nodo que falló → inicio (espera a su handler)
        self._seen_ids: set[str] = set()
        self._recovery_emitted = 0
        self.recovery_dropped = 0
        self.current_node: str | None = None
        self.failed_node: str | None = None

    def on_task_start(self, chunk: dict[str, Any]) -> str | None:
        """Registra el inicio de una tarea; devuelve el nodo hoja que empieza, o None."""
        name = chunk.get("name", "")
        if not is_leaf_node(name):
            return None
        self._started[chunk["id"]] = self._clock()
        self.current_node = name
        return name

    def on_task_end(self, namespace: Sequence[str], chunk: dict[str, Any]) -> list[RunEvent]:
        """Eventos que genera el fin de una tarea."""
        name = chunk.get("name", "")
        node = handled_node(name)
        if node is not None:
            if chunk.get("error"):
                return []
            started = self._failing.pop(node, None)
            if self.failed_node == node:
                self.failed_node = None
            return self._node_events(node, namespace, started, chunk.get("result"))

        if not is_leaf_node(name):
            return []
        started = self._started.pop(chunk.get("id"), None)
        if chunk.get("error"):
            self.failed_node = name
            self._failing[name] = started if started is not None else self._clock()
            return []
        if chunk.get("interrupts"):
            return []
        return self._node_events(name, namespace, started, chunk.get("result"))

    def closing_events(self) -> list[RunEvent]:
        """El aviso de eventos de recuperación omitidos por el tope, si hubo."""
        if not self.recovery_dropped:
            return []
        return [(RunEventType.LOG, {
            "level": "WARNING",
            "message": f"Se omitieron {self.recovery_dropped} eventos de recuperación de este tramo.",
        })]

    def _node_events(self, name: str, namespace: Sequence[str], started: float | None, result: Any) -> list[RunEvent]:
        now = self._clock()
        duration_ms = int((now - (started if started is not None else now)) * 1000)
        events: list[RunEvent] = [(RunEventType.PROGRESS, progress_payload(
            name=name, namespace=namespace, duration_ms=duration_ms, result=result, step_names=self._step_names,
        ))]
        for payload in recovery_payloads(result, namespace=namespace, seen_ids=self._seen_ids):
            if self._recovery_emitted >= self._max_recovery:
                self.recovery_dropped += 1
                continue
            self._recovery_emitted += 1
            events.append((RunEventType.RECOVERY, payload))
        return events
