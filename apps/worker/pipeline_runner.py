"""
Ejecución de un tramo del grafo de importación dentro de un job (decisiones D1, D4, N1).

Un run de importación son varios jobs: uno para empezar y uno por cada
reanudación (tras un HITL o con «Retomar»). Cada job ejecuta un **tramo**:
desde el último checkpoint hasta que el grafo se pausa, termina o falla.

    ┌ job bulk_import_start  → tramo 1 → pausa en HITL → approval_requests, run waiting_approval
    ├ (alguien responde en la web → la api encola bulk_import_resume)
    └ job bulk_import_resume → tramo 2 → END → run succeeded / failed / cancelled

El grafo no se importa acá: lo construye `graph_factory`. El worker-pipeline
usa el de `packages.bulk_import` (ver `pipeline_tasks.py`) y los tests de integración usan un
grafo de prueba con un `interrupt()`, sin LLM ni DSpace.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from langgraph.types import Command

from apps.worker.pipeline_events import (
    RunLogCollector,
    SegmentTracker,
    leaf_interrupt_ids,
    root_interrupts,
)
from packages.platform.approvals import service as approvals
from packages.platform.artifacts import ArtifactStore
from packages.platform.auth.service import load_current_user
from packages.platform.checkpoint import open_checkpointer
from packages.platform.db.session import session_scope
from packages.platform.imports import (
    NON_RESUMABLE_MESSAGE,
    NON_RESUMABLE_NODES,
    build_graph_input,
    classify_final_state,
)
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunEventType, RunStatus

logger = logging.getLogger(__name__)

# Recibe el checkpointer y devuelve el grafo compilado.
GraphFactory = Callable[[Any], Awaitable[Any]]

# Loggers cuyos WARNING+ se copian a la bitácora del run: el pipeline, los paquetes de servicios
# que usa (spec 018) y los MCP.
CAPTURED_LOGGERS = ("packages.bulk_import", "packages.clients", "packages.transforms", "mcps")


async def _still_running(session: Any, run: Any, outcome: str) -> bool:
    """
    ¿El run sigue en `running`? Si no, otro proceso ya lo cerró y no se pisa.

    Pasa, por ejemplo, si `detect_orphan_runs` lo marcó `interrupted` porque el
    worker no mandó heartbeats a tiempo pero el tramo siguió vivo. El checkpoint
    tiene el avance real: «Retomar» continúa desde ahí (re-pregunta un HITL
    pendiente o, si el grafo ya terminó, cierra el run con su estado final).
    """
    if run.status == RunStatus.RUNNING:
        return True
    await runs.append_event(
        session,
        run.id,
        RunEventType.LOG,
        {
            "level": "WARNING",
            "message": (
                f"El tramo {outcome}, pero el run ya estaba en '{run.status}' (lo cerró otro proceso). "
                "No se cambia su estado; «Retomar» continúa desde el último checkpoint."
            ),
        },
    )
    logger.warning("Run %s: el tramo %s con el run en '%s'; no se pisa el estado", run.id, outcome, run.status)
    return False


async def run_segment(
    run_id: str,
    user_id: str,
    *,
    resume: dict[str, Any] | None,
    start: bool,
    graph_factory: GraphFactory,
    step_names: Sequence[str],
    store: ArtifactStore | None = None,
) -> None:
    """
    Ejecuta un tramo del grafo del run.

    Args:
        start:  True en el primer job (el input sale de `run.input`).
        resume: `{interrupt_id: respuesta}` para reanudar tras un HITL, o None
                para retomar desde el último checkpoint (tras una falla).
    """
    run_uuid = uuid.UUID(run_id)
    store = store or ArtifactStore()

    # 1. Contrato de tareas de la plataforma: recargar el usuario y marcar el run.
    async with session_scope() as session:
        run = await runs.get_run(session, run_uuid)
        if run is None:
            logger.warning("El run %s no existe; se descarta el job", run_id)
            return
        if run.status != RunStatus.QUEUED:
            # Por ejemplo, se canceló mientras el job esperaba en la cola.
            logger.warning("El run %s está en '%s', no en cola; se descarta el job", run_id, run.status)
            return
        user = await load_current_user(session, uuid.UUID(user_id))
        if user is None:
            await runs.fail_run(session, run, "El usuario que lanzó o reanudó el run ya no está activo.")
            return
        run_input = dict(run.input or {})
        action = "Iniciado" if start else ("Reanudado" if resume else "Retomado desde el último checkpoint")
        run.thread_id = str(run.id)
        await runs.mark_running(session, run)
        await runs.append_event(session, run.id, RunEventType.LOG, {"message": f"{action} por {user.email}"})

    config = {
        "configurable": {"thread_id": str(run_uuid)},
        # Solo metadatos (D16): LangSmith muestra quién lanzó cada traza.
        "metadata": {"run_id": run_id, "user_id": user_id},
    }

    collector = RunLogCollector()
    for name in CAPTURED_LOGGERS:
        logging.getLogger(name).addHandler(collector)

    # Decide qué eventos genera cada tarea del stream (errores manejados, recuperación, tope)
    tracker = SegmentTracker(step_names)
    interrupts: dict[str, Any] = {}
    final_status: str | None = None

    async def flush_logs() -> None:
        pending = collector.drain()
        if not pending:
            return
        async with session_scope() as session:
            for entry in pending:
                await runs.append_event(session, run_uuid, RunEventType.LOG, entry)

    try:
        async with open_checkpointer() as checkpointer:
            graph = await graph_factory(checkpointer)
            graph_input: Any
            if start:
                graph_input = build_graph_input(run_input, store.prepare(run_uuid))
            elif resume:
                graph_input = Command(resume=resume)
            else:
                # «Retomar» (start=False, resume=None): comprobar el estado real del
                # checkpoint antes de invocar `astream(None)` (evita EmptyInputError
                # si el primer tramo cayó antes del primer checkpoint, y recupera
                # respuestas HITL ya confirmadas en DB si el checkpoint seguía pausado).
                snapshot = await graph.aget_state(config, subgraphs=True)
                if snapshot.created_at is None:
                    graph_input = build_graph_input(run_input, store.prepare(run_uuid))
                else:
                    active_ids = leaf_interrupt_ids(snapshot)
                    if active_ids:
                        async with session_scope() as session:
                            saved_responses = await approvals.get_resolved_responses(session, run_uuid, active_ids)
                        graph_input = Command(resume=saved_responses) if saved_responses else None
                    else:
                        graph_input = None
            try:
                # 2. El tramo: cada nodo terminado es un evento; las pausas se toman del stream (N1).
                async for namespace, mode, chunk in graph.astream(
                    graph_input, config, stream_mode=["updates", "tasks"], subgraphs=True
                ):
                    if mode == "tasks":
                        if "input" in chunk:  # empieza
                            name = tracker.on_task_start(chunk)
                            if name is not None:
                                async with session_scope() as session:
                                    run = await runs.get_run(session, run_uuid)
                                    if run is not None:
                                        await runs.set_current_node(session, run, name)
                        else:  # termina: progress y recovery del nodo (o de su error_handler)
                            events = tracker.on_task_end(namespace, chunk)
                            if events:
                                async with session_scope() as session:
                                    for event_type, payload in events:
                                        await runs.append_event(session, run_uuid, event_type, payload)
                    elif mode == "updates":
                        for item in root_interrupts(namespace, chunk):
                            interrupts[item.id] = item.value
                    await flush_logs()
                final_values = None if interrupts else (await graph.aget_state(config)).values
            finally:
                await flush_logs()

        # 3b/3c. Cierre del tramo: protegido dentro del try/except para que una falla
        # al persistir la pausa o el resultado nunca deje el run trabado en `running`.
        async with session_scope() as session:
            run = await runs.get_run_for_update(session, run_uuid)
            if run is None:
                return
            outcome = "se pausó en un HITL" if interrupts else "llegó al final del grafo"
            if not await _still_running(session, run, outcome):
                return
            if collector.dropped:
                await runs.append_event(
                    session, run.id, RunEventType.LOG,
                    {"level": "WARNING", "message": f"Se omitieron {collector.dropped} logs de este tramo."},
                )
            for event_type, payload in tracker.closing_events():
                await runs.append_event(session, run.id, event_type, payload)

            # 3b. Pausa: una solicitud por interrupt y el job termina (D4).
            if interrupts:
                await approvals.create_pending(
                    session,
                    run,
                    [approvals.PendingInterrupt(interrupt_id=iid, payload=value) for iid, value in interrupts.items()],
                )
                await runs.mark_waiting(session, run)
                return

            # 3c. Fin del grafo: estado del run según pipeline_status / termination (D13).
            final_status, message, result = classify_final_state(final_values or {})
            if final_status == "succeeded":
                await runs.finish_run(session, run, result)
            elif final_status == "cancelled":
                await runs.cancel_run(session, run, message or "Importación cancelada por el operador.")
            else:
                await runs.append_event(session, run.id, RunEventType.RESULT, result)
                await runs.fail_run(session, run, message or "El pipeline falló.", resumable=False)
    except Exception as exc:
        # 3a. Falla: no se miran los interrupts del snapshot (N1). Se puede
        # retomar salvo que haya muerto dentro de un nodo no idempotente (N4).
        node = tracker.failed_node or tracker.current_node
        resumable = node not in NON_RESUMABLE_NODES
        message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        if node:
            message = f"Falló el nodo {node}. {message}"
        if not resumable:
            message = f"{message}\n{NON_RESUMABLE_MESSAGE}"
        async with session_scope() as session:
            run = await runs.get_run_for_update(session, run_uuid)
            if run is not None and await _still_running(session, run, "falló"):
                await runs.fail_run(session, run, message, resumable=resumable)
        raise
    finally:
        for name in CAPTURED_LOGGERS:
            logging.getLogger(name).removeHandler(collector)

    # Los efímeros se borran al cerrar el run bien o cancelado; si falló quedan
    # para depurar (la limpieza por antigüedad queda para más adelante, D18).
    if final_status in ("succeeded", "cancelled"):
        store.remove_work(run_uuid)
