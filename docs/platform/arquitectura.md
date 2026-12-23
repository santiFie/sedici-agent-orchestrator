# Arquitectura de la plataforma

[← Índice](README.md)

## 1. Resumen

La plataforma es un **monolito modular**: un solo código base del que salen varios procesos con responsabilidades distintas, en **dos imágenes** de Docker. Todos comparten PostgreSQL y el volumen `/data`:

| Proceso | Qué hace | Qué NO hace | Entrada |
|---|---|---|---|
| **api** | Atiende HTTP: páginas Jinja, API JSON, streams SSE. Valida sesión y permisos. Encola jobs. | No ejecuta trabajo largo. Un request nunca espera a que termine un run. | `apps/api/main.py` |
| **worker** (imagen 1) | Tareas de plataforma: el diagnóstico y la detección de runs huérfanos (periódica). | No importa `packages/bulk_import`. No atiende HTTP. | `apps/worker/main.py` |
| **worker-pipeline** (imagen 2) | Ejecuta el pipeline de importación (`packages/bulk_import`) por tramos, hasta cada pausa HITL o el final. Escribe estado, eventos, solicitudes HITL y checkpoints. | No atiende HTTP. | `apps/worker/pipeline_main.py` |
| **postgres** | Datos de la app (schema `app`), cola de jobs (`procrastinate`) y checkpoints de LangGraph (`langgraph`). También es el canal de señalización (`LISTEN/NOTIFY`). | — | `docker-compose.platform.yml` |

La imagen 1 (`api`, `worker`, `migrate`) tiene solo `apps/` y `packages/`; la imagen 2 suma `packages/bulk_import/`, `mcps/`, `agent_prompts/` y las dependencias del pipeline (ver [ADR 0005](../adr/0005-pipeline-en-worker.md)).

```mermaid
graph LR
  B[Navegador<br/>Jinja + HTMX] -- "HTML / form POST<br/>cookie de sesión" --> API
  B -- "SSE (EventSource)" --> API
  C[Cliente JSON<br/>curl, scripts] -- "/api/* + Origin" --> API

  subgraph "Proceso api (FastAPI)"
    API[routers JSON<br/>vistas web<br/>SSE]
  end
  subgraph "Proceso worker (imagen 1)"
    W[diagnostic_run<br/>detect_orphan_runs]
  end
  subgraph "Proceso worker-pipeline (imagen 2)"
    WP[bulk_import_start<br/>bulk_import_resume<br/>grafo de bulk_import]
  end

  API -- "INSERT job (defer)" --> PG[(PostgreSQL<br/>app · procrastinate · langgraph)]
  PG -- "NOTIFY job nuevo" --> W
  PG -- "NOTIFY job nuevo" --> WP
  W -- "UPDATE runs / INSERT run_events<br/>+ NOTIFY run_events" --> PG
  WP -- "runs / run_events / approval_requests<br/>checkpoints" --> PG
  API -- "inputs/ · artefactos" --- D[(volumen /data)]
  WP -- "work/ · artifacts/" --- D
  PG -- "NOTIFY run_events" --> API
```

**Regla central:** la `api` y el `worker` **no se hablan directamente**. Toda la coordinación pasa por la base:

- La **cola de Procrastinate** lleva el pedido de trabajo de la api al worker.
- Las tablas **`runs` y `run_events`** llevan el resultado y el progreso del worker a la api.
- **`LISTEN/NOTIFY`** es el timbre que avisa a los dos lados que hay novedades, así no hace falta hacer polling.

Esto permite reiniciar la `api` (por un deploy) sin cortar los runs en curso, y sumar réplicas de los workers sin tocar la `api`. Los archivos de los runs (CSV subidos, workspace, artefactos) viajan por el volumen `/data`, montado en la misma ruta en la api y en los workers.

## 2. Capas del código

```mermaid
graph TD
  subgraph apps
    WEB[apps/web/views<br/>HTML]
    ROUTES[apps/api/routes<br/>JSON]
    FLOWS[apps/api/flows.py<br/>casos de uso]
    SSE[apps/api/sse.py]
    TASKS[apps/worker/tasks.py]
  end
  subgraph packages/platform
    AUTH[auth]
    RBAC[rbac]
    RUNS[runs]
    AUDIT[audit]
    QUEUE[queue]
    DB[db: modelos + migraciones]
  end
  WEB --> FLOWS
  ROUTES --> FLOWS
  WEB --> SSE
  ROUTES --> SSE
  FLOWS --> AUTH & RBAC & RUNS & AUDIT & QUEUE
  SSE --> RUNS
  TASKS --> RUNS & AUTH & QUEUE
  AUTH & RBAC & RUNS & AUDIT --> DB
```

| Capa | Responsabilidad | Ejemplo |
|---|---|---|
| **Vistas web** (`apps/web/views`) | Traducen formularios a llamadas a flujos y renderizan templates. | `POST /runs/diagnostic` → `flows.launch_diagnostic` → redirección 303 |
| **Routers JSON** (`apps/api/routes`) | Traducen JSON a llamadas a flujos y devuelven modelos Pydantic. | `POST /api/runs/diagnostic` → `flows.launch_diagnostic` → 202 + `RunOut` |
| **Flujos** (`apps/api/flows.py`) | Casos de uso. Validan, llaman a los servicios, auditan y hacen `commit`. Tanto la web como la API los usan, así que se comportan igual. | `create_user_with_invite`, `login`, `launch_diagnostic` |
| **Servicios** (`packages/platform/*/service.py`) | Operaciones sobre la base. No hacen commit y no saben nada de HTTP. | `runs.append_event`, `auth.resolve_session` |
| **Modelos** (`packages/platform/db/models`) | Tablas SQLAlchemy del schema `app`. | `User`, `Run`, `RunEvent` |

La dependencia siempre apunta hacia abajo: `packages/platform` no importa nada de `apps/`.

## 3. Ciclo de vida de un run (vista general)

```mermaid
sequenceDiagram
  autonumber
  participant B as Navegador
  participant A as api
  participant DB as PostgreSQL
  participant W as worker

  B->>A: POST /runs/diagnostic (cookie)
  A->>DB: valida sesión + permiso runs:diagnostic.run
  A->>DB: INSERT runs (queued) + run_events(status) ; COMMIT
  A->>DB: INSERT procrastinate_jobs (defer) → NOTIFY
  A-->>B: 303 → /runs/{id}
  B->>A: GET /runs/{id} (HTML con los eventos actuales)
  B->>A: GET /runs/{id}/stream?after=N (SSE)
  A->>DB: LISTEN run_events
  DB-->>W: NOTIFY: hay un job
  W->>DB: toma el job (FOR UPDATE SKIP LOCKED)
  loop cada paso
    W->>DB: INSERT run_events + NOTIFY ; COMMIT
    DB-->>A: NOTIFY run_events (run_id)
    A->>DB: SELECT eventos con id > cursor
    A-->>B: event: run-event / run-progress (HTML)
  end
  W->>DB: UPDATE runs (succeeded) + evento final ; COMMIT
  A-->>B: event: close → la página se recarga una vez
```

El detalle de cada paso está en [worker.md](worker.md) y [runs-y-eventos.md](runs-y-eventos.md).

## 4. Frontera con el pipeline (`packages/bulk_import/`)

Solo el **worker-pipeline** importa `packages/bulk_import/`. La api y el worker liviano nunca lo hacen (lo verifica `tests/unit/platform/test_image_boundary.py`):

- La api encola las tareas del pipeline **por nombre** y valida los CSV con `packages/csv_rules`, las mismas reglas que usa el nodo `ValidateInputCSVs`.
- El worker-pipeline compila `packages.bulk_import.graph.create_graph()` con `AsyncPostgresSaver` y traduce su streaming a `run_events` (ver [importaciones.md](importaciones.md)).
- Los `interrupt()` del pipeline (contrato `HitlRequest`) dejan el run en `waiting_approval` y crean filas en `approval_requests`. La web los muestra como formularios (ver [hitl.md](hitl.md)).
- El usuario solo llega al grafo como metadatos del run (`config["metadata"]`), para las trazas de LangSmith. Pasarlo por el *runtime context* (`context_schema`) queda para la fase 4, cuando lo necesiten las tools del agente.

`make up` y `langgraph dev` siguen funcionando igual, con su propio checkpointer: los threads de la plataforma no se ven en Studio.

## 5. Decisiones relacionadas

- [ADR 0001: monorepo incremental](../adr/0001-monorepo-incremental.md)
- [ADR 0005: el pipeline corre en proceso en un worker propio](../adr/0005-pipeline-en-worker.md)
- [ADR 0002: Jinja + HTMX](../adr/0002-jinja-htmx.md)
- [ADR 0003: Procrastinate como cola](../adr/0003-procrastinate.md)
- [ADR 0004: sesiones opacas en Postgres](../adr/0004-sesiones-postgres.md)
- Análisis previo (local, fuera del control de versiones): `docs/architecture/`.
