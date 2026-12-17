# Implementation Plan: Cancelar, retomar y recuperar importaciones

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`cancel_import` y `resume_import` en `import_flows.py` bloquean el run con `get_run_for_update`.
`detect_orphan_runs` (`@queue_app.periodic`, worker liviano) cruza `procrastinate_jobs` y
`procrastinate_workers` con un único umbral compartido con Procrastinate. Decisiones D13, D14, N4, N7.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: Procrastinate (tareas periódicas, heartbeat de workers)

**Storage**: `runs` (`resumable`, `current_node`), tablas de Procrastinate

**Testing**: pytest (regla `orphan_outcome`, páginas); integración del runner

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service + workers

**Performance Goals**: detección en ≤ 2 min

**Constraints**: `APP_STALLED_WORKER_SECONDS` ≥ 3 × `APP_WORKER_HEARTBEAT_SECONDS`

**Scale/Scope**: N/A

## Constitution Check

| Principio | Estado |
|---|---|
| III. Contrato de errores | ✅ sin reintentos automáticos; `ImportToDspace` no se retoma ante resultado desconocido |
| VI. Trazabilidad | ✅ cancelaciones y reanudaciones auditadas |

## Project Structure

### Documentation (this feature)

```text
specs/012-run-lifecycle-control/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/importaciones.md` §5 y §7, `docs/platform/worker.md`
§5 (runs huérfanos).

### Source Code (repository root)

```text
apps/api/import_flows.py         # cancel_import, resume_import
apps/api/routes/imports.py       # /api/runs/{id}/cancel|resume
apps/web/views/imports.py        # /runs/{id}/cancel|resume
apps/worker/tasks.py             # detect_orphan_runs
packages/platform/imports/       # orphan_outcome
packages/platform/runs/service.py   # get_run_for_update, requeue, interrupt_run
```

### Tests

- `tests/unit/platform/test_imports_contract.py`, `test_import_pages.py`.
- `tests/integration/imports/test_import_runner.py`.

## Complexity Tracking

Sin violaciones.
