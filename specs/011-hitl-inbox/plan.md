# Implementation Plan: Bandeja de revisiones humanas (HITL)

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`approvals/service.py` registra los interrupts del tramo, marca los anteriores como `superseded` y
resuelve con un `UPDATE` condicional. `apps/web/hitl_forms.py` genera los campos desde el JSON
Schema y renderiza markdown con `markdown-it-py` sin HTML. Decisiones D5, D6, D7, D9, N6.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: `markdown-it-py`, `jsonschema`, Jinja2 (macros)

**Storage**: tabla `approval_requests` (migración `0005`)

**Testing**: pytest (formularios contra los campos reales de `core`, permisos, páginas)

**Target Platform**: Linux, Docker Compose

**Project Type**: web-service + worker

**Performance Goals**: N/A

**Constraints**: el pipeline no conoce usuarios; el mapeo tipo → permiso vive en la plataforma

**Scale/Scope**: un puñado de tipos de HITL

## Constitution Check

| Principio | Estado |
|---|---|
| VI. Trazabilidad | ✅ cada interrupt es un `approval_request`; resolución auditada |
| VIII. Autorización por permisos | ⚠️ `error_review` sin permiso tras el merge (spec 015) |

## Project Structure

### Documentation (this feature)

```text
specs/011-hitl-inbox/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/hitl.md`.

### Source Code (repository root)

```text
packages/platform/approvals/
├── models.py           # KIND_PERMISSIONS, required_permission
└── service.py          # registrar, superseder, resolver
packages/platform/db/models/approvals.py
apps/api/import_flows.py           # resolve_approval, coerce_form_values, validate_values
apps/api/routes/approvals.py
apps/web/hitl_forms.py             # form_fields, render_markdown
apps/web/views/approvals.py
apps/web/templates/approvals/, partials/hitl_evidence.html, partials/hitl_option_form.html
```

### Tests

- `tests/unit/platform/test_hitl_forms.py` (incluye el test de permisos por tipo, en xfail estricto
  hasta la spec 015), `test_import_pages.py`.
- `tests/integration/imports/test_import_runner.py`.

## Complexity Tracking

Sin violaciones de diseño; la deuda del permiso de `error_review` queda en la spec 015.
