# Plataforma web: documentación técnica

Documentación de la aplicación que envuelve al pipeline de importación: API HTTP, frontend Jinja, workers de jobs y base de datos. Cubre la **fase 1 («plataforma base»)** y la **fase 2 («pipeline como run»)**: lanzar importaciones desde la web, seguirlas en vivo y resolver sus HITL desde una bandeja. Todavía no incluye el agente.

## Por dónde empezar

| Si querés... | Leé |
|---|---|
| Entender qué procesos hay y cómo se comunican | [arquitectura.md](arquitectura.md) |
| Levantar todo en tu máquina | [desarrollo.md](desarrollo.md) |
| Agregar o entender un endpoint | [api.md](api.md) |
| Agregar o entender una tarea de fondo | [worker.md](worker.md) |
| Entender cómo corre una importación (tramos, estados, archivos) | [importaciones.md](importaciones.md) |
| Entender la bandeja HITL o agregar un HITL nuevo | [hitl.md](hitl.md) |
| Entender cómo se sigue un run en vivo (SSE) | [runs-y-eventos.md](runs-y-eventos.md) |
| Login, sesiones, permisos, invitaciones | [auth-rbac.md](auth-rbac.md) |
| Agregar una página o un parcial HTMX | [web.md](web.md) |
| Crear una migración o mirar la base | [base-de-datos.md](base-de-datos.md) |
| Saber por qué se decidió algo | [../adr/](../adr/README.md) |

## Mapa del código

```
apps/
  api/        Proceso HTTP (FastAPI): API JSON en /api, SSE, middlewares, CLI
  web/        Templates Jinja, estáticos (HTMX vendorizado) y vistas HTML
  worker/     Workers (Procrastinate): tareas de plataforma (imagen 1) y
              pipeline_*.py, que ejecutan el pipeline (solo imagen 2)
packages/
  platform/   Código compartido por api y workers: config, db, auth, rbac,
              runs (estado + eventos), aprobaciones HITL, artefactos,
              checkpointer, importaciones, auditoría, cola
  csv_rules/  Reglas de los CSV de entrada (las usan la api y el pipeline)
core/         Pipeline de importación
```

`apps/web` no es un proceso aparte: el proceso `api` monta sus vistas y sirve sus estáticos.

La planificación de la fase 2 (opciones analizadas y decisiones) está en [plan-fase-2.md](plan-fase-2.md).

## Estado por fases

| Fase | Contenido | Estado |
|---|---|---|
| 1. Plataforma base | Postgres, auth + RBAC, API, worker, web Jinja/HTMX, runs con SSE | ✅ |
| 2. Pipeline como run | worker-pipeline, checkpointer Postgres, bandeja HITL, artefactos | ✅ esta rama |
| 3. Capa de dominio | Funciones puras (crosswalk, dedup, enriquecimiento, SAF) separadas de los nodos | Pendiente |
| 4. Agente | Supervisor + subagentes, MCP propio, registro de tools con permisos, chat | Pendiente |
| 5. Consolidación | `core` → `packages/bulk_import`, `mcps` → `services/mcps`, S3 | Pendiente |

La justificación de este orden está en [ADR 0001](../adr/0001-monorepo-incremental.md).
