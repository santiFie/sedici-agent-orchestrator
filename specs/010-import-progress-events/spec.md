# Feature Specification: Progreso de la importación nodo por nodo

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Mostrar en vivo en qué paso del pipeline va una
importación, cuánto tardó cada nodo, los avisos del pipeline y cuándo espera una decisión humana.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Ver en qué paso va mi importación (Priority: P1)

El catalogador abre el detalle del run y ve la fase y el nodo actual, el paso `n/16`, la duración
de cada nodo y una barra de progreso que avanza en vivo.

**Why this priority**: una importación dura horas; sin esto es una caja negra.

**Independent Test**: con el grafo de prueba, cada nodo terminado produce un evento `progress` que
aparece en la página.

**Acceptance Scenarios**:

1. **Given** un run en curso, **When** termina un nodo de `PIPELINE_STEPS`, **Then** se emite un
   `progress` con nodo, fase, duración y paso/total.
2. **Given** un nodo fuera de `PIPELINE_STEPS` (HITL, ingesta), **When** termina, **Then** se emite
   un `progress` con `step = null` que no mueve la barra.
3. **Given** un nodo que dejó un error en `node_errors`, **When** termina, **Then** el evento incluye
   ese error.

---

### User Story 2 - Ver los avisos del pipeline (Priority: P2)

Los `WARNING` y errores que registran `core` y los MCPs aparecen como eventos del run.

**Why this priority**: ayuda a diagnosticar sin entrar a los logs del contenedor.

**Independent Test**: un `logger.warning` en un nodo aparece como evento `log`.

**Acceptance Scenarios**:

1. **Given** un logger de `core` o `mcps` que emite `WARNING` o más, **When** corre el tramo, **Then**
   se agrega un evento `log` (máximo 200 por tramo).

---

### User Story 3 - Enterarme de que el run espera una decisión (Priority: P1)

Cuando el pipeline se pausa, el detalle del run muestra un enlace a la solicitud pendiente.

**Why this priority**: sin el aviso, el run parece colgado.

**Independent Test**: al pausarse en un HITL se emite un evento `approval` con el id y el título.

**Acceptance Scenarios**:

1. **Given** un grafo que llega a un `interrupt()`, **When** el worker lo detecta, **Then** emite
   `approval` con `approval_id`, `kind` y `title`, y guarda `runs.current_node`.

### Edge Cases

- Un interrupt se propaga desde el subgrafo y desde la raíz: se cuenta una sola vez (solo `ns == ()`).
- Después de una excepción, el snapshot puede listar un interrupt ya respondido: no se usa.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El worker MUST recorrer `graph.astream(..., stream_mode=["updates", "tasks"],
  subgraphs=True)` y traducir los chunks a `run_events`.
- **FR-002**: Los eventos MUST NOT contener el estado del grafo (rutas del servidor, datos
  voluminosos).
- **FR-003**: Los interrupts MUST tomarse del stream y solo del namespace raíz; nunca del snapshot
  después de un error.
- **FR-004**: El total de pasos MUST salir de `PIPELINE_STEPS` de `core/graph.py`.
- **FR-005**: El worker MUST guardar en `runs.current_node` el último nodo que empezó.

### Key Entities

- **ProgressEvent**: `node`, `phase`, `duration_ms`, `step`, `total`, `node_error`.
- **ApprovalEvent**: `approval_id`, `kind`, `title`.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Cada nodo terminado se ve en la página en menos de 1 s.
- **SC-002**: Ninguna solicitud de aprobación "fantasma" tras un error.

## Assumptions

- Reutiliza el SSE de la spec 006 sin cambios.
