# Implementation Plan: Auditoría

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`packages/platform/audit/service.py` agrega eventos a la sesión del flujo que los origina, sin hacer
commit: el flujo confirma acción y evento juntos. Vista HTML en `apps/web/views/admin.py`.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: SQLAlchemy 2.0 async, Jinja2

**Storage**: tabla `audit_events` (schema `app`)

**Testing**: pytest

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: N/A

**Constraints**: misma transacción que la acción auditada

**Scale/Scope**: uso interno

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ es la implementación de la regla de auditoría |
| VIII. Autorización por permisos | ✅ `admin:audit.read` |

## Project Structure

### Documentation (this feature)

```text
specs/005-audit-log/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/auth-rbac.md` §6.

### Source Code (repository root)

```text
packages/platform/audit/service.py
packages/platform/db/models/      # AuditEvent
apps/api/flows.py, apps/api/import_flows.py, apps/api/cli.py   # puntos que auditan
apps/web/views/admin.py           # /admin/audit
apps/web/templates/admin/audit.html
```

### Tests

- `tests/unit/platform/test_web_pages.py` (vista y permiso).
- `tests/integration/platform/test_platform_auth.py`.

## Complexity Tracking

Sin violaciones.
