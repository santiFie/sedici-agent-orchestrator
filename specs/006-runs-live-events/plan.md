# Implementation Plan: Runs con progreso en vivo

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Procrastinate sobre PostgreSQL como cola (ADR 0003). `runs/service.py` escribe estado y eventos
con `pg_notify('run_events', run_id)` en la misma transacción. `apps/api/sse.py` hace `LISTEN` antes
de leer, usa `run_events.id` como cursor y comparte el algoritmo entre el stream JSON y el HTML.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: Procrastinate, psycopg 3 (conexión dedicada para `LISTEN`), FastAPI
`StreamingResponse`, HTMX + extensión SSE

**Storage**: `runs`, `run_events` (schema `app`), `procrastinate_jobs` (schema `procrastinate`)

**Testing**: pytest (formato SSE offline; run de diagnóstico y replay en integración)

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service + worker

**Performance Goals**: latencia de evento < 1 s

**Constraints**: payload del NOTIFY = solo `run_id` (límite de 8 KB)

**Scale/Scope**: una conexión Postgres por stream abierto

## Constitution Check

| Principio | Estado |
|---|---|
| III. Contrato de errores | ✅ un fallo queda en el run y sus eventos; sin reintentos automáticos |
| VII. Monolito modular | ✅ api y worker se coordinan solo por PostgreSQL |
| VIII. Autorización por permisos | ✅ el worker recarga al usuario; visibilidad con `runs:view_all` |

## Project Structure

### Documentation (this feature)

```text
specs/006-runs-live-events/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/runs-y-eventos.md`, `docs/platform/worker.md` §1–4,
ADR 0003.

### Source Code (repository root)

```text
packages/platform/
├── queue.py                 # queue_app, nombres de tareas y colas
└── runs/
    ├── models.py            # RunStatus, RunEventType, RunEventOut
    ├── service.py           # create_run, mark_running, append_event, finish_run, fail_run
    └── notify.py            # LISTEN run_events
apps/api/
├── sse.py                   # stream_run_events
├── flows.py                 # launch_diagnostic
└── routes/runs.py           # /api/runs...
apps/worker/tasks.py         # diagnostic_run
apps/web/views/runs.py, templates/runs/, partials/run_*.html, static/js/app.js
```

### Tests

- `tests/unit/platform/test_sse.py`, `test_queue_config.py`.
- `tests/integration/platform/test_platform_runs.py` (diagnóstico por cola, replay con
  `Last-Event-ID`).

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|---|---|---|
| Una conexión Postgres por stream | `LISTEN` necesita una conexión fija en autocommit | Un único `LISTEN` por proceso con reparto interno agrega complejidad innecesaria para uso interno |
