# Implementation Plan: Login local y sesiones

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Sesiones opacas en PostgreSQL con cookie `HttpOnly` (ADR 0004), Argon2id con `pwdlib`, throttle en
memoria por IP y por cuenta, y un middleware ASGI que valida `Origin` en requests mutantes. Los
casos de uso viven en `apps/api/flows.py` y los usan por igual la API JSON y las vistas web.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI, `pwdlib[argon2]`, SQLAlchemy 2.0 async

**Storage**: tablas `users`, `auth_identities`, `user_sessions` (schema `app`)

**Testing**: pytest; unitarios offline con `dependency_overrides`, integración contra la api real

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: validación de sesión con una consulta indexada por request

**Constraints**: compatible con `EventSource` (la cookie viaja sola; sin tokens en la URL)

**Scale/Scope**: una réplica de api (throttle en memoria)

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ login, fallos y logout auditados |
| VIII. Autorización por permisos | ✅ sesiones opacas hasheadas, cookie `HttpOnly`, validación de `Origin` |
| IX. Configuración por entorno | ✅ `APP_SESSION_TTL_HOURS`, `APP_SESSION_COOKIE_SECURE`, `APP_ALLOWED_ORIGIN`, límites de login |

## Project Structure

### Documentation (this feature)

```text
specs/002-local-login-sessions/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/auth-rbac.md` §1–3, `docs/platform/api.md`
(§3.1 CSRF, §7 limitaciones); ADR 0004 (sesiones en Postgres).

### Source Code (repository root)

```text
packages/platform/auth/
├── models.py          # CurrentUser inmutable
├── passwords.py       # Argon2id + hash ficticio
├── service.py         # crear/resolver/revocar sesiones
├── throttle.py        # límite por IP y bloqueo progresivo por cuenta
└── dependencies.py    # get_current_user, get_db
apps/api/
├── flows.py           # login, logout, change_password
├── middleware.py      # OriginCheckMiddleware
└── routes/auth.py     # /api/auth/login|logout|me
apps/web/views/
├── auth.py            # /login, /logout
└── account.py         # /account/password
```

### Tests

- `tests/unit/platform/test_passwords.py`, `test_throttle.py`, `test_origin_middleware.py`,
  `test_web_pages.py`.
- `tests/integration/platform/test_platform_auth.py`.

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|---|---|---|
| Throttle en memoria del proceso | Alcanza con una réplica de api | Persistirlo en Postgres se deja para la spec de endurecimiento de auth |
