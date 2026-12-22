# Implementation Plan: Base de la plataforma

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Monorepo incremental: `apps/` (procesos) y `packages/` (código compartido) conviven con `core/` sin
modificarlo. Una imagen Docker con dos targets, Compose aparte del stack del pipeline, PostgreSQL
único con tres schemas y Alembic como única vía de cambio de esquema.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI, Uvicorn, SQLAlchemy 2.0 async, Alembic, psycopg 3 (+ pool),
Procrastinate, pydantic-settings, watchfiles

**Storage**: PostgreSQL 17 (`pgvector/pgvector:pg17`), volumen `/data`

**Testing**: pytest (`tests/unit/platform`, `tests/integration/platform`)

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service (monolito modular)

**Performance Goals**: uso interno, decenas de usuarios

**Constraints**: no romper `make up`, `langgraph dev` ni `pytest tests/unit`

**Scale/Scope**: una réplica por proceso

## Constitution Check

| Principio | Estado |
|---|---|
| II. Pipeline modular | ✅ `core/` no se reestructura; solo el worker-pipeline lo importa |
| VII. Monolito modular | ✅ tres procesos, comunicación solo por PostgreSQL y `/data`, Alembic |
| IX. Configuración por entorno | ✅ `Settings` con prefijo `APP_`; `.env.example` documenta las variables |

## Project Structure

### Documentation (this feature)

```text
specs/001-platform-foundation/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/arquitectura.md`, `docs/platform/base-de-datos.md`,
`docs/platform/desarrollo.md`; ADR 0001 (monorepo incremental) y ADR 0003 (Procrastinate).

### Source Code (repository root)

```text
pyproject.toml                    # extras platform y dev
docker-compose.platform.yml       # postgres, migrate, api, worker, worker-pipeline
deploy/docker/app.Dockerfile      # targets platform (imagen 1) y pipeline (imagen 2)
alembic.ini
.env.example                      # variables APP_*
packages/platform/
├── config.py                     # Settings (pydantic-settings)
├── queue.py                      # procrastinate.App único
└── db/
    ├── base.py                   # Base con schema "app" y convención de nombres
    ├── session.py                # get_db / session_scope
    ├── models/
    └── migrations/versions/      # 0001 esquema · 0002 procrastinate · 0003 seed
apps/api/main.py                  # create_app()
apps/worker/main.py               # worker liviano
Makefile                          # targets platform-*
```

**Structure Decision**: imports absolutos `packages.platform...` y `apps...`; `packages/` nunca se
agrega al `sys.path` porque `platform` taparía el módulo de la stdlib.

### Tests

- `tests/unit/platform/test_image_boundary.py`, `test_queue_config.py`.
- `tests/integration/platform/` (requiere `make platform-up`).

## Complexity Tracking

Sin violaciones.
