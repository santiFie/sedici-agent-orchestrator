# Implementation Plan: Pipeline configurable por entorno

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

Cambios acotados en `core` y `mcps` para la fase 2, ajustados en el merge de `develop`
(`db7d350`): defaults vacíos en `core/utils/config.py`, validación de URL en
`core/clients/base_client.py` y en `_build_minio_client`, `CUSTOM_REGEX_FILE` por entorno con
escritura atómica, `format: file-path` en `core/nodes/dedup_review.py`, reglas de columnas en
`packages/csv_rules`.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: python-dotenv

**Storage**: N/A

**Testing**: pytest (tests de `core` existentes + tests nuevos de D10)

**Target Platform**: host (`langgraph dev`) y contenedor (worker-pipeline)

**Project Type**: librería (pipeline)

**Performance Goals**: N/A

**Constraints**: no reestructurar `core` (principio II)

**Scale/Scope**: ~10 archivos de `core` y `mcps`

## Constitution Check

| Principio | Estado |
|---|---|
| II. Pipeline modular | ✅ cambios de integración, sin reestructurar |
| IX. Configuración por entorno | ⚠️ `.env.pipeline.example` incompleto (spec 015) |

## Project Structure

### Documentation (this feature)

```text
specs/014-core-env-decoupling/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/plan-fase-2.md` (D9, D10, N8),
`docs/platform/desarrollo.md` §2.

### Source Code (repository root)

```text
core/utils/config.py                        # PROJECT_ROOT, URLs sin default
core/clients/base_client.py                 # error si falta CROSSWALK_API_URL
core/clients/dspace_import_client.py        # MissingCredentialsError, URL sin reescribir
core/nodes/ingest_nodes.py                  # _build_minio_client exige MINIO_ENDPOINT
core/nodes/source_to_generic/helpers.py     # CUSTOM_REGEX_FILE
core/nodes/curation_nodes.py, validation_node.py, dedup_review.py
mcps/dspace_mcp/src/config.py, docker-compose.yml
packages/csv_rules/__init__.py
.env.pipeline.example
```

### Tests

- `tests/unit/test_dspace_import_flow.py`, `tests/unit/nodes/test_ingest_nodes.py`,
  `tests/unit/nodes/test_curation_nodes.py`, `tests/unit/test_hitl_resume_determinism.py`,
  `tests/unit/platform/test_csv_rules.py`.

## Complexity Tracking

Sin violaciones de diseño; los pendientes de FR-003 y del `.env.pipeline.example` pasan a la spec 015.
