# Feature Specification: Auditoría

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de las fases 1 y 2. Registro de quién hizo qué, cuándo y desde dónde,
con una vista de consulta para administradores.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Consultar la bitácora (Priority: P1)

Un administrador revisa los últimos eventos para saber quién lanzó, aprobó o canceló una
importación, o quién cambió los roles de un usuario.

**Why this priority**: la plataforma escribe en un repositorio institucional; hay que poder
reconstruir las decisiones.

**Independent Test**: aprobar una importación y ver el evento `hitl.resolved` con el run, el tipo
de revisión y la opción elegida en `/admin/audit`.

**Acceptance Scenarios**:

1. **Given** un usuario con `admin:audit.read`, **When** abre Auditoría, **Then** ve los eventos más
   recientes con actor, acción, objetivo, IP y fecha.
2. **Given** un usuario sin ese permiso, **When** entra por URL, **Then** recibe 403.

---

### User Story 2 - Registrar sin perder eventos (Priority: P1)

Cada acción relevante deja su evento, y si la acción no se confirma tampoco queda el evento.

**Why this priority**: una bitácora con huecos o con eventos de acciones revertidas no sirve.

**Independent Test**: una acción que falla dentro de la transacción no deja evento.

**Acceptance Scenarios**:

1. **Given** una acción auditada, **When** se confirma, **Then** su evento se confirma en la misma
   transacción.

### Edge Cases

- Login fallido de un email inexistente: el email intentado queda en `target`.
- Volumen: la tabla crece sin política de retención (ver roadmap).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El sistema MUST registrar: `auth.login`, `auth.login_failed`, `auth.logout`,
  `auth.password_set`, `auth.password_changed`, `admin.user_invited`, `admin.user_reinvited`,
  `admin.user_roles_changed`, `admin.user_activated`, `admin.user_deactivated`, `runs.launched`,
  `imports.launched`, `imports.cancelled`, `imports.resumed`, `hitl.resolved` y
  `cli.create_admin`.
- **FR-002**: Cada evento MUST guardar actor, acción, objetivo, datos adicionales, IP y fecha.
- **FR-003**: El evento MUST confirmarse en la misma transacción que la acción.
- **FR-004**: La vista `/admin/audit` MUST requerir `admin:audit.read`.

### Key Entities

- **AuditEvent**: actor (usuario o nulo), acción, objetivo, `data` JSON, IP, fecha.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Toda acción de la lista FR-001 produce exactamente un evento.

## Assumptions

- La consulta es una lista de los eventos recientes; filtros y exportación quedan para más adelante.
