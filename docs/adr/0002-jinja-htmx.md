# ADR 0002: Frontend server-side con Jinja + HTMX

- **Estado:** Aceptado
- **Fecha:** 2026-11-30

## Contexto

La interfaz necesita:

- Login.
- Administración de usuarios.
- Lanzar y monitorear runs con progreso en vivo.
- Más adelante, una bandeja HITL y un chat con el agente.

El equipo es principalmente Python, y el análisis de `docs/architecture/frontend.md` concluye que la mayoría de las pantallas son formularios, tablas y monitoreo.

## Decisión

- Las páginas se renderizan en el servidor con **Jinja2**, desde `apps/web` y montadas por el proceso `api`.
- La interactividad se resuelve con **HTMX 2.x + su extensión SSE**, vendorizados con versión fija y sin CDN ni build.
- El JavaScript propio es mínimo (`static/js/app.js`).
- Si una vista concreta necesita estado rico en el cliente, se suma una **isla React** puntual (ver `docs/platform/web.md` §7).

## Alternativas consideradas

- **SPA React + Vite + TanStack:** suma Node, un cliente generado desde OpenAPI, ruteo y manejo de sesión en el cliente. Es más mantenimiento para pantallas que no lo necesitan.
- **Solo Jinja + JS vanilla:** el streaming en vivo y las redirecciones parciales terminan reimplementando lo que HTMX ya resuelve.

## Consecuencias

- Hay un solo lenguaje en el día a día, sin build ni `package-lock.json`.
- Las vistas reutilizan los mismos flujos que la API JSON (`apps/api/flows.py`).
- La protección CSRF se resuelve con la validación de `Origin` y `SameSite=Lax`, sin tokens en los formularios.
- Las vistas muy interactivas (por ejemplo, el editor de deduplicación) pueden requerir una isla React, con su propio build.
- HTMX 4.x ya salió: hay que planificar la migración junto con la extensión SSE.
