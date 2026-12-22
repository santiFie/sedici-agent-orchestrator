# Implementation Plan: Progreso de la importación nodo por nodo

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`pipeline_events.py` traduce los chunks de `astream` a eventos (`progress`, `log`, `approval`);
`pipeline_runner.py` aplica la regla de detección de pausas (N1) y un handler de logging copia los
`WARNING`+ de `core` y `mcps`. Decisión D12.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: LangGraph 1.2 (`astream` con `subgraphs=True`)

**Storage**: `run_events`, `runs.current_node`

**Testing**: pytest con un grafo falso; integración del runner

**Target Platform**: Linux, Docker Compose

**Project Type**: worker

**Performance Goals**: un evento por nodo, en su propia transacción

**Constraints**: máximo 200 logs por tramo; sin estado del grafo en los eventos

**Scale/Scope**: 16 pasos en `PIPELINE_STEPS`

## Constitution Check

| Principio | Estado |
|---|---|
| II. Pipeline modular | ✅ el conteo sale de `PIPELINE_STEPS` |
| III. Contrato de errores | ✅ `node_errors` del nodo viaja en el evento |
| VI. Trazabilidad | ✅ progreso, avisos y pausas visibles |

## Project Structure

### Documentation (this feature)

```text
specs/010-import-progress-events/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/importaciones.md` §6 y §9, `docs/platform/runs-y-eventos.md`.

### Source Code (repository root)

```text
apps/worker/pipeline_events.py    # chunks → eventos
apps/worker/pipeline_runner.py    # regla de interrupts, current_node, handler de logs
apps/web/templates/runs/detail.html, partials/run_event.html, run_progress.html, run_approval.html
```

### Tests

- `tests/unit/platform/test_pipeline_events.py`.
- `tests/integration/imports/test_import_runner.py`.

## Complexity Tracking

Sin violaciones. A revisar en la spec 015: los nodos y eventos que agregó el contrato de errores de
`develop` (eventos de recuperación, métricas por lote).
