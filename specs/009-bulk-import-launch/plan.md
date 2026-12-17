# Implementation Plan: Lanzar una importación masiva desde la web

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`import_flows.launch_import` valida parámetros y archivos, los guarda con `ArtifactStore`, crea el
run y lo encola por nombre. Las reglas de columnas se extrajeron a `packages/csv_rules` (sin pandas)
para compartirlas entre la api y `core/nodes/validation_node.py`. Decisiones D8, D8.1, D8.2, D15,
N2.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI (`UploadFile`), `python-multipart`

**Storage**: volumen `/data/runs/{id}/inputs/`; tabla `runs`

**Testing**: pytest

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service

**Performance Goals**: subidas por streaming sin cargar el archivo en memoria

**Constraints**: `APP_MAX_UPLOAD_MB` (200)

**Scale/Scope**: CSV de hasta decenas de miles de filas

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ `ArtifactStore`; `imports.launched` auditado |
| VII. Monolito modular | ✅ la api valida sin importar `core` (usa `packages/csv_rules`) |
| VIII. Autorización por permisos | ✅ `workflow:bulk_import.run` |

## Project Structure

### Documentation (this feature)

```text
specs/009-bulk-import-launch/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/importaciones.md` §3–4.

### Source Code (repository root)

```text
packages/csv_rules/__init__.py         # reglas de columnas compartidas
packages/platform/imports/__init__.py  # ImportParams, build_graph_input
packages/platform/artifacts.py         # ArtifactStore (subida por streaming)
apps/api/import_flows.py               # launch_import
apps/api/routes/imports.py             # POST /api/imports
apps/web/views/imports.py, templates/imports/new.html
core/nodes/validation_node.py          # usa packages/csv_rules
```

### Tests

- `tests/unit/platform/test_csv_rules.py`, `test_imports_contract.py`, `test_import_pages.py`,
  `test_artifacts.py`.

## Complexity Tracking

Sin violaciones.
