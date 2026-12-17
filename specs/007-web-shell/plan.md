# Implementation Plan: Interfaz web base

**Branch**: `feature/platform-base` | **Date**: 2026-12-17 | **Spec**: [spec.md](./spec.md)

**Note**: plan *as-built*. Describe lo implementado antes de adoptar Spec Kit; no tiene `tasks.md`.

## Summary

`apps/web` no es un proceso: el proceso `api` monta sus routers y sirve `/static`. `rendering.py`
centraliza `Jinja2Templates`, el contexto común (`current_user`, `P`) y los filtros. CSS propio con
tokens y modo oscuro; ~40 líneas de JS.

## Technical Context

**Language/Version**: Python 3.12, HTML/CSS, JavaScript mínimo

**Primary Dependencies**: Jinja2, HTMX 2.0.11, htmx-ext-sse 2.2.4

**Storage**: N/A

**Testing**: pytest con `TestClient` sin `lifespan` y `dependency_overrides`

**Target Platform**: navegadores modernos

**Project Type**: web (server-side rendering)

**Performance Goals**: N/A

**Constraints**: sin Node; funciona sin JavaScript

**Scale/Scope**: ~20 templates

## Constitution Check

| Principio | Estado |
|---|---|
| VII. Monolito modular | ✅ Jinja + HTMX vendorizado (ADR 0002) |
| VIII. Autorización por permisos | ✅ la UI oculta acciones, el servidor las controla |

## Project Structure

### Documentation (this feature)

```text
specs/007-web-shell/
├── spec.md
└── plan.md
```

Documentación técnica vigente: `docs/platform/web.md`, ADR 0002.

### Source Code (repository root)

```text
apps/web/
├── rendering.py              # render, render_fragment, filtros
├── views/__init__.py, common.py (safe_next, redirect), home.py
├── templates/base.html, home.html, errors/, partials/flash.html
└── static/css/app.css, js/app.js, vendor/
apps/api/main.py              # monta vistas, /static y handlers 401/403/404
```

### Tests

- `tests/unit/platform/test_web_pages.py`.

## Complexity Tracking

Sin violaciones.
