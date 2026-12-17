# Implementation Plan: Descarga de artefactos de una importación

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`ArtifactStore` en disco (`/data/runs/{id}/`) con lista fija de artefactos (D17); el SAF se zipea
bajo demanda con escritura atómica (`.zip.tmp` → `.zip`). Las rutas de artefactos van explícitas en
el input del grafo para que existan durante una pausa (N3). Decisión D8.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI `FileResponse`, `zipfile`

**Storage**: volumen `/data`

**Testing**: pytest

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: el zip se regenera solo si el SAF cambió

**Constraints**: api y workers montan `/data` en la misma ruta

**Scale/Scope**: SAF de miles de ítems

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ acceso único por `ArtifactStore` |
| IX. Configuración por entorno | ✅ `APP_DATA_DIR` |

## Project Structure

### Documentation (this feature)

```text
specs/013-run-artifacts/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/importaciones.md` §4.

### Source Code (repository root)

```text
packages/platform/artifacts.py      # ArtifactStore, ARTIFACTS
apps/api/import_flows.py            # listado y descarga
apps/api/routes/imports.py, apps/web/views/runs.py
apps/web/templates/runs/detail.html
```

### Tests

- `tests/unit/platform/test_artifacts.py`.

## Complexity Tracking

Sin violaciones.
