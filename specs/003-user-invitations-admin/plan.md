# Implementation Plan: Alta por invitación y administración de usuarios

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Flujos de administración en `apps/api/flows.py` (`create_user_with_invite`, reinvitación, roles,
activación) sobre los servicios de `packages/platform/auth`. Tokens de acción hasheados en
`auth_action_tokens`; CLI de bootstrap idempotente.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI, SQLAlchemy 2.0 async, `pwdlib[argon2]`

**Storage**: `users`, `auth_identities`, `auth_action_tokens`, `user_roles` (schema `app`)

**Testing**: pytest (unitarios de páginas y permisos; integración del flujo de invitación)

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: N/A

**Constraints**: sin SMTP; sin credenciales en migraciones

**Scale/Scope**: decenas de usuarios

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ todas las acciones administrativas auditadas |
| VIII. Autorización por permisos | ✅ `require_permission(ADMIN_USERS_MANAGE)`; protección contra auto-bloqueo |

## Project Structure

### Documentation (this feature)

```text
specs/003-user-invitations-admin/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/auth-rbac.md` §4, `docs/platform/api.md`.

### Source Code (repository root)

```text
apps/api/
├── cli.py                # create-admin (idempotente)
├── flows.py              # invitar, reinvitar, roles, (des)activar, set_password
└── routes/admin.py       # /api/admin/users...
apps/web/
├── views/admin.py        # /admin/users
├── views/auth.py         # /set-password
└── templates/admin/users.html, auth/set_password.html
packages/platform/auth/service.py   # tokens de acción
Makefile                  # platform-create-admin, platform-create-admin-dev
```

### Tests

- `tests/unit/platform/test_web_pages.py`, `test_permissions.py`.
- `tests/integration/platform/test_platform_auth.py` (invitación de punta a punta, 403 en admin).

## Complexity Tracking

Sin violaciones.
