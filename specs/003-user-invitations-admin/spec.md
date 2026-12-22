# Feature Specification: Alta por invitación y administración de usuarios

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 1. Un administrador da de alta usuarios por invitación,
les asigna roles y los activa o desactiva; el primer administrador se crea por CLI.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Invitar a una persona (Priority: P1)

Un administrador carga email, nombre y roles de una persona nueva y obtiene un link de un solo uso
para que ella defina su contraseña. No hay registro público ni envío de emails.

**Why this priority**: es la única forma de sumar usuarios.

**Independent Test**: invitar a un usuario con rol `catalogador`, abrir el link en una ventana
privada, definir la contraseña y entrar.

**Acceptance Scenarios**:

1. **Given** un admin con `admin:users.manage`, **When** invita a un email nuevo, **Then** se crea el
   usuario sin contraseña y la UI muestra un link `/set-password?token=…` válido por 48 h.
2. **Given** un link válido, **When** la persona define una contraseña de al menos 10 caracteres,
   **Then** el token se consume, se crea su identidad local y es redirigida a `/login`.
3. **Given** un link ya usado o vencido, **When** se abre, **Then** se informa que no es válido.

---

### User Story 2 - Gestionar usuarios existentes (Priority: P1)

Un administrador cambia los roles de un usuario, lo desactiva o lo reactiva, y genera un link nuevo
si la persona perdió el suyo u olvidó su contraseña.

**Why this priority**: sin esto no se pueden revocar accesos.

**Independent Test**: desactivar a un usuario con sesión abierta y verificar que su request
siguiente recibe 401.

**Acceptance Scenarios**:

1. **Given** un usuario activo, **When** el admin lo desactiva, **Then** se revocan todas sus
   sesiones.
2. **Given** un usuario, **When** el admin pide "Nuevo link", **Then** los links anteriores sin usar
   se invalidan y se genera uno nuevo (sirve como reseteo asistido).
3. **Given** el admin logueado, **When** intenta desactivarse o quitarse `admin:users.manage`,
   **Then** la operación se rechaza.

---

### User Story 3 - Crear el primer administrador (Priority: P1)

Quien instala la plataforma crea el primer admin desde la terminal, sin credenciales en el código ni
en las migraciones.

**Why this priority**: sin un primer admin no se puede invitar a nadie.

**Independent Test**: `make platform-create-admin ADMIN_EMAIL=… ADMIN_NAME=…` pide la contraseña y
deja un usuario con rol `admin`; repetirlo no duplica nada.

**Acceptance Scenarios**:

1. **Given** una base migrada sin usuarios, **When** se corre el comando, **Then** se crea el usuario
   con rol `admin`.
2. **Given** el usuario ya existe, **When** se repite, **Then** solo se asegura que tenga el rol
   `admin`.

### Edge Cases

- Invitar un email que ya existe: se rechaza con un mensaje claro.
- Faltan las migraciones de seed: el CLI informa que no existe el rol `admin`.
- Usuario sin permiso que entra a `/admin/users` por URL: 403.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El alta de usuarios MUST hacerse solo por invitación de alguien con
  `admin:users.manage`.
- **FR-002**: Las invitaciones MUST usar tokens de un solo uso, guardados como hash, con vencimiento
  (`APP_INVITE_TTL_HOURS`, 48 h).
- **FR-003**: Ningún admin MUST conocer la contraseña de otro usuario.
- **FR-004**: El admin MUST poder asignar roles, desactivar, reactivar y regenerar el link de un
  usuario.
- **FR-005**: Un usuario MUST NOT poder desactivarse ni quitarse `admin:users.manage` a sí mismo.
- **FR-006**: El CLI `python -m apps.api.cli create-admin` MUST ser idempotente y pedir la contraseña
  por prompt.
- **FR-007**: Invitaciones, reinvitaciones, cambios de rol, (des)activaciones, contraseñas
  definidas y el bootstrap por CLI MUST auditarse.
- **FR-008**: El sistema MUST exponer `GET|POST /api/admin/users` y
  `POST /api/admin/users/{id}/roles|deactivate|invite`, y las páginas `/admin/users` y
  `/set-password`.

### Key Entities

- **AuthActionToken**: token de un solo uso (`invite`, `password_reset`) con hash, vencimiento y
  consumo.
- **UserRole**: asignación de roles a un usuario.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Un admin da de alta a una persona y ésta entra en menos de 2 minutos.
- **SC-002**: Ninguna migración ni archivo versionado contiene credenciales de usuarios.

## Assumptions

- No hay SMTP: el admin entrega el link por un canal interno.
- "Olvidé mi contraseña" de autoservicio queda fuera de alcance (ver roadmap).
