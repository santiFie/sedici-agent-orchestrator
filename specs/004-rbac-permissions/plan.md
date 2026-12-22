# Implementation Plan: Permisos y roles (RBAC)

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Catálogo de permisos en código (`permissions.py`), sembrado en la base por migraciones
idempotentes (`0003`, `0005`). `get_current_user` arma un `CurrentUser` con permisos frescos en cada
request y `require_permission` es una dependency factory. El worker usa `load_current_user`.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI (dependencias), SQLAlchemy 2.0 async, Alembic

**Storage**: `roles`, `permissions`, `user_roles`, `role_permissions` (schema `app`)

**Testing**: pytest

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: una consulta de permisos por request

**Constraints**: ningún control por nombre de rol

**Scale/Scope**: decenas de permisos y roles

## Constitution Check

| Principio | Estado |
|---|---|
| VII. Monolito modular | ✅ seed por migración Alembic |
| VIII. Autorización por permisos | ✅ es la implementación de este principio |

## Project Structure

### Documentation (this feature)

```text
specs/004-rbac-permissions/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/auth-rbac.md` §5, `docs/platform/hitl.md` §1–2.

### Source Code (repository root)

```text
packages/platform/rbac/
├── permissions.py     # catálogo de códigos
├── seed.py            # seed_permissions (idempotente)
└── service.py         # permisos efectivos
packages/platform/auth/dependencies.py   # get_current_user, require_permission
packages/platform/approvals/models.py    # KIND_PERMISSIONS (HITL → permiso)
packages/platform/db/migrations/versions/0003_*, 0005_*
```

### Tests

- `tests/unit/platform/test_permissions.py`, `test_hitl_forms.py` (mapeo de kinds).
- `tests/integration/platform/test_platform_auth.py` (403 en admin).

## Complexity Tracking

Sin violaciones. Pendiente conocido tras el merge de `develop`: el kind `error_review` no tiene
permiso (spec 015).
