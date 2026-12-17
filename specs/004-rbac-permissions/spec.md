# Feature Specification: Permisos y roles (RBAC)

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de las fases 1 y 2. Autorización con permisos atómicos agrupados en
roles editables, aplicada en endpoints, vistas, visibilidad de recursos y tareas del worker.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Cada persona hace solo lo que su rol permite (Priority: P1)

Un catalogador lanza importaciones y resuelve revisiones; un revisor ve todos los runs y resuelve
revisiones; un admin hace todo. Lo que no le corresponde no aparece en la UI y, si se fuerza por
URL, se rechaza.

**Why this priority**: es el requisito de seguridad central de una app multiusuario.

**Independent Test**: con un usuario `catalogador`, `/admin/users` devuelve 403 y el enlace no
aparece en la barra.

**Acceptance Scenarios**:

1. **Given** un usuario sin `admin:users.manage`, **When** pide un endpoint de administración,
   **Then** recibe 403.
2. **Given** un usuario sin `runs:view_all`, **When** pide un run ajeno, **Then** recibe 404 (no se
   revela que existe).
3. **Given** un usuario al que le quitaron un permiso, **When** hace la request siguiente, **Then**
   el cambio ya aplica (los permisos se recargan en cada request).

---

### User Story 2 - Roles de sistema listos al instalar (Priority: P1)

Al migrar una base nueva quedan creados el catálogo de permisos y los roles `admin`, `catalogador`
y `revisor`, sin usuarios.

**Why this priority**: sin roles sembrados no se puede asignar nada.

**Independent Test**: `make platform-migrate` en una base vacía deja los tres roles con sus
permisos; repetirlo no cambia nada.

**Acceptance Scenarios**:

1. **Given** una base vacía, **When** se aplican las migraciones, **Then** existen todos los
   permisos del catálogo y los tres roles de sistema.
2. **Given** un admin que modificó un rol que no es de sistema, **When** se aplica una migración de
   seed nueva, **Then** ese cambio no se pisa.

---

### User Story 3 - Las tareas de fondo respetan la identidad actual (Priority: P2)

Un job encolado por un usuario que después fue desactivado no se ejecuta con sus permisos viejos.

**Why this priority**: evita escaladas por jobs encolados antes de un cambio de permisos.

**Independent Test**: desactivar al usuario entre el encolado y la ejecución hace fallar el run.

**Acceptance Scenarios**:

1. **Given** un job con `user_id`, **When** el worker lo toma, **Then** recarga usuario y permisos
   desde la base; si el usuario está inactivo, el run falla.

### Edge Cases

- Un tipo de HITL sin permiso mapeado: solo lo resuelve quien tiene `admin:roles.manage`.
- La pantalla para editar los permisos de un rol todavía no existe (ver roadmap).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El código MUST verificar permisos atómicos del catálogo, nunca nombres de rol.
- **FR-002**: El sistema MUST ofrecer `require_permission(code)` como dependencia que responde 403.
- **FR-003**: La visibilidad de recursos ajenos MUST resolverse con 404.
- **FR-004**: Los templates MUST mostrar u ocultar acciones según
  `current_user.has_permission(...)`, sin que eso reemplace los controles del servidor.
- **FR-005**: El catálogo MUST incluir al menos: `admin:users.manage`, `admin:roles.manage`,
  `admin:audit.read`, `runs:diagnostic.run`, `runs:view_all`, `workflow:bulk_import.run` y un
  permiso `hitl:*` por tipo de HITL.
- **FR-006**: Las migraciones MUST sembrar de forma idempotente el catálogo y los roles de sistema
  (`seed_permissions`).
- **FR-007**: Las tareas del worker MUST recargar el usuario y sus permisos a partir del `user_id`.

### Key Entities

- **Permission**: código atómico (`dominio:acción`) con descripción.
- **Role**: agrupador editable; los de sistema se marcan como tales.
- **CurrentUser**: vista inmutable del usuario con sus permisos efectivos para una request o un job.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Ninguna comparación con nombres de rol en `apps/` ni `packages/` (verificable con grep).
- **SC-002**: Quitar un permiso tiene efecto en la request siguiente.

## Assumptions

- Taxonomía futura `tool:*` para las tools del agente (fase 4).
- La separación de funciones (quien lanza no aprueba) se logra quitando `hitl:approve_import` a un
  rol, sin cambiar código.
