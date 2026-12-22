# Implementation Plan: Worker del pipeline con checkpoints persistentes

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Segunda imagen (`target pipeline`) con las dependencias del pipeline. `run_segment()` compila
`core.graph.create_graph(checkpointer)` con un `AsyncPostgresSaver` abierto por job y recorre
`astream`. Migración `0004` crea el schema `langgraph` y llama a `PostgresSaver.setup()` con una
conexión en autocommit (usa `CREATE INDEX CONCURRENTLY`). Decisiones D1–D4, ADR 0005.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: LangGraph 1.2, `langgraph-checkpoint-postgres`, `psycopg-pool`,
Procrastinate

**Storage**: schema `langgraph`; volumen `/data`

**Testing**: pytest; integración del runner con un grafo de prueba (solo Postgres)

**Target Platform**: Linux, Docker Compose

**Project Type**: worker

**Performance Goals**: compilar el grafo por job (sin red) es barato

**Constraints**: concurrencia 1; imagen de ~3 GB (torch CPU)

**Scale/Scope**: un worker-pipeline

## Constitution Check

| Principio | Estado |
|---|---|
| II. Pipeline modular | ✅ se usa `create_graph()` sin reestructurar `core` |
| VI. Trazabilidad | ✅ reanudación determinista desde el checkpoint |
| VII. Monolito modular | ✅ solo el worker-pipeline importa `core`; checkpointer por migración |

## Project Structure

### Documentation (this feature)

```text
specs/008-pipeline-worker/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/worker.md` §5, `docs/platform/importaciones.md` §1–2,
`docs/platform/plan-fase-2.md` (D1–D4), ADR 0005.

### Source Code (repository root)

```text
deploy/docker/app.Dockerfile           # target pipeline
docker-compose.platform.yml            # servicio worker-pipeline, volumen /data
.env.pipeline.example
packages/platform/checkpoint/__init__.py   # open_checkpointer, setup_checkpointer_schema
packages/platform/db/migrations/versions/0004_checkpointer_langgraph.py
apps/worker/
├── pipeline_main.py                   # app de Procrastinate de la imagen 2
├── pipeline_tasks.py                  # bulk_import_start / bulk_import_resume
└── pipeline_runner.py                 # run_segment
```

### Tests

- `tests/unit/platform/test_image_boundary.py`.
- `tests/integration/imports/test_import_runner.py` (grafo de prueba con `interrupt()`).

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|---|---|---|
| Dos imágenes | Aislar dependencias pesadas del pipeline | Una sola imagen haría que la api cargue torch y los MCPs |
