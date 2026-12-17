# Feature Specification: Cancelar, retomar y recuperar importaciones

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Controlar el ciclo de vida de una importación: cancelarla
mientras espera una decisión, retomarla después de una falla o de la caída del worker, y detectar
runs huérfanos.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Retomar después de una falla (Priority: P1)

Un nodo falló por un problema puntual o el worker se reinició. El catalogador aprieta "Retomar" y el
pipeline continúa desde el último checkpoint, sin repetir revisiones ya respondidas.

**Why this priority**: rehacer una importación de horas por una falla puntual es inaceptable.

**Independent Test**: con un run `interrupted`, "Retomar" lo pone en cola y continúa desde el nodo
que falló.

**Acceptance Scenarios**:

1. **Given** un run `failed` con `resumable = true` o `interrupted`, **When** se pide "Retomar",
   **Then** vuelve a `queued` y se encola `bulk_import_resume` sin respuesta.
2. **Given** un run que falló dentro de `ImportToDspace`, **When** se mira el detalle, **Then** no se
   ofrece "Retomar" y se avisa que hay que verificar en DSpace.

---

### User Story 2 - Cancelar una importación en pausa (Priority: P2)

Mientras el run espera una decisión, el catalogador decide no seguir y lo cancela.

**Why this priority**: evita runs colgados indefinidamente.

**Independent Test**: cancelar un run en `waiting_approval` lo deja `cancelled` y sus solicitudes
pendientes `cancelled`.

**Acceptance Scenarios**:

1. **Given** un run en `waiting_approval`, **When** se cancela, **Then** el run y sus solicitudes
   pendientes quedan cancelados y se audita.
2. **Given** un run en otro estado, **When** se intenta cancelar, **Then** se rechaza.

---

### User Story 3 - Detectar runs huérfanos (Priority: P1)

Si el worker-pipeline muere de golpe (OOM, reinicio), sus runs no quedan "Ejecutándose" para
siempre: el sistema los marca como interrumpidos para que se puedan retomar.

**Why this priority**: sin esto, un crash deja la UI mintiendo.

**Independent Test**: matar el worker en medio de un run; a los ~60 s el run pasa a `interrupted`.

**Acceptance Scenarios**:

1. **Given** un job de `bulk_import` en `doing` sin heartbeat hace más de
   `APP_STALLED_WORKER_SECONDS`, **When** corre la detección periódica, **Then** el run pasa a
   `interrupted` (o `failed` si murió en `ImportToDspace`).
2. **Given** un run `queued` cuyo job viejo quedó colgado pero hay otro job en cola, **When** corre la
   detección, **Then** no se toca.

### Edge Cases

- Dos personas actúan a la vez sobre el mismo run: la fila se bloquea (`SELECT ... FOR UPDATE`) y la
  segunda ve el estado que dejó la primera.
- Un tramo sigue vivo después de que lo marcaron: no pisa el estado que ya cambió.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Solo los runs en `waiting_approval` MUST poder cancelarse.
- **FR-002**: "Retomar" MUST estar disponible para `failed` con `resumable` e `interrupted`, salvo
  si el fallo ocurrió dentro de `ImportToDspace` (N4).
- **FR-003**: Una tarea periódica del worker liviano MUST detectar runs huérfanos cada minuto según
  la regla `orphan_outcome`.
- **FR-004**: Cancelar, resolver y retomar MUST bloquear la fila del run antes de cambiar su estado.
- **FR-005**: Endpoints: `POST /api/runs/{id}/cancel`, `POST /api/runs/{id}/resume` y sus
  equivalentes web; requieren `workflow:bulk_import.run`.
- **FR-006**: Cancelar y retomar MUST auditarse.

### Key Entities

- **Run.resumable / Run.current_node**: indican si se puede retomar y dónde quedó.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un run huérfano se marca en menos de 2 minutos.
- **SC-002**: Retomar nunca repite un HITL ya respondido ni relanza la importación en DSpace.

## Assumptions

- Partir `ImportToDspace` en "lanzar" y "esperar" para poder retomarlo queda fuera de alcance.
