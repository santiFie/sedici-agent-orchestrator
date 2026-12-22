# Feature Specification: Bandeja de revisiones humanas (HITL)

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2. Cuando el pipeline necesita una decisión humana, la
pregunta aparece en una bandeja, la resuelve quien tiene el permiso correspondiente desde un
formulario generado a partir de la pregunta, y el run continúa.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Resolver una revisión pendiente (Priority: P1)

Un revisor abre la Bandeja, entra a una solicitud, ve la evidencia (tablas, valores, diferencias)
y elige una opción, completando los campos que pida.

**Why this priority**: sin esto el pipeline queda detenido en cada HITL.

**Independent Test**: con un run pausado en `approve_import`, aprobar desde la web encola la
reanudación y el run sigue.

**Acceptance Scenarios**:

1. **Given** una solicitud pendiente y el permiso de su tipo, **When** el revisor envía una opción
   válida, **Then** la solicitud queda `resolved`, el run vuelve a `queued` y se encola
   `bulk_import_resume` con la respuesta.
2. **Given** valores que no respetan el esquema de la opción, **When** se envían, **Then** el
   formulario muestra el error y el run sigue en pausa.
3. **Given** dos personas que responden a la vez, **When** llegan las dos respuestas, **Then** solo una
   gana y la otra recibe 409.

---

### User Story 2 - Ver solo lo que puedo resolver (Priority: P1)

La Bandeja lista las solicitudes pendientes de los runs que el usuario puede ver y cuyo tipo puede
resolver.

**Why this priority**: separación de funciones y foco de trabajo.

**Independent Test**: un usuario sin `hitl:approve_import` no ve las aprobaciones finales.

**Acceptance Scenarios**:

1. **Given** un usuario sin el permiso del tipo, **When** abre la solicitud, **Then** puede verla
   si ve el run, pero no resolverla.
2. **Given** un run ajeno sin `runs:view_all`, **When** se pide la solicitud, **Then** 404.

---

### User Story 3 - Subir un archivo como respuesta (Priority: P2)

Una opción pide un CSV corregido; la web muestra un campo de subida, guarda el archivo en el run y
responde al pipeline con su ruta.

**Why this priority**: el operador no tiene acceso al sistema de archivos del servidor.

**Independent Test**: un campo con `format: file-path` se dibuja como subida de archivo y la API
JSON rechaza rutas en ese campo (422).

**Acceptance Scenarios**:

1. **Given** una opción con un campo `format: file-path`, **When** se adjunta un CSV, **Then** se
   guarda en `inputs/` y la respuesta lleva su ruta.

### Edge Cases

- Respuesta inválida para el pipeline: `ask_human` vuelve a preguntar; es una solicitud nueva y la
  anterior queda `resolved`.
- Un tramo nuevo genera otra pregunta mientras una seguía pendiente: la vieja queda `superseded`.
- Run cancelado con solicitudes pendientes: quedan `cancelled`.
- Tipo de HITL sin permiso mapeado: solo lo resuelve quien tiene `admin:roles.manage`.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Cada pausa MUST registrarse como `approval_request` con `run_id`, `interrupt_id`,
  `kind`, `node`, `payload` (el `HitlRequest` completo) y `required_permission`.
- **FR-002**: Los estados MUST ser `pending`, `resolved`, `cancelled` y `superseded`.
- **FR-003**: Resolver MUST hacerse una sola vez (`UPDATE ... WHERE status = 'pending'`).
- **FR-004**: Una única vista genérica MUST dibujar cualquier `HitlRequest`: título, severidad,
  resumen en markdown sin HTML, `feedback`, bloques de evidencia (`text`, `key_value`, `table`,
  `code`, `diff`) y un formulario por opción.
- **FR-005**: Los campos MUST generarse desde el JSON Schema de la opción (string, uuid, file-path,
  integer/number, boolean, enum); un tipo no soportado MUST hacer fallar los tests.
- **FR-006**: La api MUST convertir y validar los valores contra el esquema antes de encolar.
- **FR-007**: Cada tipo de HITL MUST mapearse a un permiso `hitl:*`.
- **FR-008**: Endpoints: `GET /api/approvals`, `GET /api/approvals/{id}`,
  `POST /api/approvals/{id}/resolve`, y las páginas `/approvals` y `/approvals/{id}`.
- **FR-009**: Cada resolución MUST auditarse (`hitl.resolved`).

### Key Entities

- **ApprovalRequest**: pregunta pendiente de un run, con su respuesta y quién la dio.
- **HitlRequest / HitlResponse**: contrato de `core/utils/hitl.py`.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un HITL nuevo del pipeline no requiere una vista nueva (solo su permiso).
- **SC-002**: Ninguna respuesta se aplica dos veces.

## Assumptions

- Después del merge de `develop`, los tipos `dedup_error_review` y `dspace_target_review` se
  reemplazaron por el `error_review` genérico. La spec 015 le dio el permiso `hitl:error_review`
  y retiró `hitl:dedup_review` y `hitl:dspace_target` (migración `0006`).
