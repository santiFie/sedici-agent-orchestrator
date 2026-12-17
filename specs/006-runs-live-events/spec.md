# Feature Specification: Runs con progreso en vivo

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 1. Modelo de "run" (ejecución larga en segundo plano) con
eventos, seguimiento en vivo por SSE que sobrevive a recargas y cortes de red, y un run de
diagnóstico para validar la cadena completa sin depender del pipeline.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Lanzar un trabajo y seguirlo en vivo (Priority: P1)

Un usuario lanza un run de diagnóstico y ve cómo avanza paso a paso, sin recargar la página.

**Why this priority**: es el contrato que reutilizan las importaciones y, más adelante, los runs
del agente.

**Independent Test**: lanzar el diagnóstico desde Ejecuciones y ver la barra de progreso avanzar un
paso por segundo hasta "Completado".

**Acceptance Scenarios**:

1. **Given** un usuario con `runs:diagnostic.run`, **When** lanza un diagnóstico, **Then** el run
   aparece en cola, pasa a ejecutándose y termina en completado, y cada paso se ve en vivo.
2. **Given** un diagnóstico con "simular una falla", **When** corre, **Then** termina en fallido con
   el mensaje de error visible.

---

### User Story 2 - No perder eventos al recargar o perder la conexión (Priority: P1)

El usuario recarga la página o pierde la red a mitad del run y, al volver, ve el historial completo
y el vivo continúa sin duplicados.

**Why this priority**: los runs de importación duran horas; perder el hilo los vuelve opacos.

**Independent Test**: recargar a mitad del run muestra todos los eventos previos y el progreso
sigue; reconectar con `Last-Event-ID` reenvía solo lo posterior.

**Acceptance Scenarios**:

1. **Given** un run en curso, **When** se recarga la página, **Then** se renderizan todos los eventos
   existentes y el stream continúa desde el último.
2. **Given** un corte de red, **When** el navegador reconecta con `Last-Event-ID`, **Then** recibe
   solo los eventos posteriores.
3. **Given** un run que llega a un estado terminal, **When** el stream lo detecta, **Then** envía
   `close` y la página se actualiza una vez.

---

### User Story 3 - Ver mis runs (y los de todos, si corresponde) (Priority: P2)

Un usuario lista sus runs; quien tiene `runs:view_all` ve los de todos.

**Why this priority**: necesario para operar, pero el detalle individual ya entrega valor.

**Independent Test**: dos usuarios lanzan runs; cada uno ve solo los suyos salvo el revisor.

**Acceptance Scenarios**:

1. **Given** un usuario sin `runs:view_all`, **When** lista runs, **Then** solo ve los propios.

### Edge Cases

- El worker no está corriendo: el run queda "En cola".
- Falla el encolado: el run se marca fallido.
- Usuario desactivado antes de que el job empiece: el run falla.
- Muchas pestañas abiertas: cada stream ocupa una conexión de Postgres (límite conocido).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Un run MUST tener tipo, estado, creador, input JSON, error y fechas de creación,
  inicio y fin.
- **FR-002**: Los estados MUST ser `queued`, `running`, `waiting_approval`, `succeeded`, `failed`,
  `cancelled` e `interrupted`; los cuatro últimos (salvo `waiting_approval`) son terminales.
- **FR-003**: Los eventos MUST tener un id global creciente, tipo (`status`, `log`, `progress`,
  `result`, `error`, `approval`) y payload JSON.
- **FR-004**: Agregar un evento MUST notificar a los interesados en la misma transacción.
- **FR-005**: El stream SSE MUST reproducir los eventos posteriores a `max(Last-Event-ID, after)`,
  seguir en vivo, mandar un heartbeat cada 15 s y cerrarse al llegar a un estado terminal.
- **FR-006**: El trabajo MUST ejecutarse en un worker, nunca dentro del request HTTP.
- **FR-007**: El job MUST llevar solo ids y parámetros simples; la tarea recarga al usuario.
- **FR-008**: Cada evento MUST confirmarse en su propia transacción para verse en vivo.
- **FR-009**: Las tareas MUST NOT reintentarse en forma automática salvo que lo declaren.
- **FR-010**: Endpoints: `POST /api/runs/diagnostic`, `GET /api/runs`, `GET /api/runs/{id}`,
  `GET /api/runs/{id}/events` (SSE JSON) y las páginas `/runs`, `/runs/{id}`,
  `/runs/{id}/stream` (SSE HTML).

### Key Entities

- **Run**: ejecución larga con estado y vínculo al creador (y a un thread de LangGraph en fase 2).
- **RunEvent**: hecho ordenado de un run; su id es el cursor SSE.
- **Job**: pedido en la cola de Procrastinate, con lock `run:{id}`.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un evento escrito por el worker aparece en el navegador en menos de 1 s.
- **SC-002**: Recargar o reconectar no pierde ni duplica eventos.
- **SC-003**: Reiniciar la api no corta los runs en curso.

## Assumptions

- La retención de `run_events` queda para una spec posterior.
- El run de diagnóstico es una herramienta de verificación, no una funcionalidad de negocio.
