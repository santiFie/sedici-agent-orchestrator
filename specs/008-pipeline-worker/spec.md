# Feature Specification: Worker del pipeline con checkpoints persistentes

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Ejecutar el grafo de importación de `core` dentro de un
worker propio, por tramos, con su estado guardado en PostgreSQL para que una pausa HITL de días no
ocupe procesos y un reinicio no pierda el avance.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Una pausa larga no ocupa recursos (Priority: P1)

El pipeline se detiene a esperar una decisión humana. Mientras tanto, el worker queda libre para
otros runs; cuando alguien responde, la ejecución sigue desde donde quedó.

**Why this priority**: las revisiones humanas pueden tardar días; bloquear un worker por run sería
inviable.

**Independent Test**: con un grafo de prueba que tiene un `interrupt()`, el job termina en la pausa
y un segundo job reanuda desde el checkpoint.

**Acceptance Scenarios**:

1. **Given** un run que llega a un HITL, **When** el grafo se pausa, **Then** el job termina y el run
   queda en `waiting_approval`.
2. **Given** una pausa respondida, **When** se encola la reanudación, **Then** el grafo continúa desde
   el último checkpoint sin re-ejecutar nodos ya completados.

---

### User Story 2 - Aislar el pipeline del resto de la plataforma (Priority: P1)

Las dependencias pesadas del pipeline (LLM, torch, MCPs) viven solo en el worker que lo ejecuta; la
api y el worker liviano siguen siendo livianos.

**Why this priority**: un fallo o un upgrade del pipeline no debe tumbar la api.

**Independent Test**: `test_image_boundary.py` verifica que la imagen 1 no importa `core`.

**Acceptance Scenarios**:

1. **Given** las dos imágenes, **When** se construyen, **Then** solo `worker-pipeline` contiene `core/`,
   `mcps/` y `agent_prompts/`, y escucha solo la cola `bulk_import`.

### Edge Cases

- Dos jobs del mismo run: el lock `run:{id}` impide que corran a la vez.
- `core/graph.py` compila un grafo al importarse con `run_until_complete`: se importa en un hilo
  aparte para no chocar con el event loop de Procrastinate.
- Un nodo `async def` que bloquea el loop congela los heartbeats del worker (por eso los nodos de
  `core` hacen la E/S bloqueante en threads).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El grafo MUST ejecutarse en proceso dentro del worker-pipeline, sin LangGraph Server.
- **FR-002**: El checkpointer MUST ser `AsyncPostgresSaver` en el schema `langgraph`, creado por una
  migración Alembic fuera de transacción; `thread_id = str(run.id)`, sin FKs entre schemas.
- **FR-003**: Cada job MUST ejecutar un tramo: desde el último checkpoint hasta una pausa, el final o
  un error. Reanudar MUST ser otro job.
- **FR-004**: Las tareas MUST ser `bulk_import_start` y `bulk_import_resume`, en la cola
  `bulk_import`, encoladas por nombre desde la api.
- **FR-005**: Un job cuyo run ya no está en `queued` al empezar MUST descartarse.
- **FR-006**: El worker-pipeline MUST correr con concurrencia 1 y un pool de conexiones chico al
  checkpointer.

### Key Entities

- **Checkpoint**: estado del grafo por thread (schema `langgraph`).
- **Tramo (segment)**: una ejecución parcial del grafo dentro de un job.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un run pausado no consume ningún job activo.
- **SC-002**: Reiniciar el worker-pipeline no pierde avance más allá del nodo en curso.

## Assumptions

- `make up` y `langgraph dev` siguen con su propio checkpointer; los threads de la plataforma no se
  ven en Studio.
- El usuario llega al grafo solo como metadatos del run (D16); `context_schema` queda para la fase 4.
