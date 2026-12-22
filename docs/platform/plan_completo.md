# Plan: monorepo incremental — Fase 1 «Plataforma base» (FastAPI + Jinja/HTMX + Postgres + Procrastinate)

## Contexto

El repo hoy contiene solo el pipeline de importación (`core/`). La tesis necesita una aplicación web completa, con varios usuarios, roles y un agente que use herramientas sueltas por MCP. Desde ese agente, el pipeline end-to-end queda como una herramienta más. Ya decidimos evolucionar **este mismo repo** a un monorepo (`apps/` + `packages/`) de forma **incremental**, sin romper el pipeline. Cada fase sale en su propia rama desde `develop`.

**Decisiones tomadas:**
- **Rama base:** primero se mergea `feature/error_handling` en `develop`, porque trae el contrato HITL, los gates y el dry-run. La rama nueva sale de ese `develop`.
- **Frontend:** Jinja + HTMX, vendorizado, sin Node. Todo el contenido Jinja vive en `apps/web`. Las islas React se suman más adelante, solo si alguna vista las necesita.
- **Tools del agente:** esquema mixto. Los servicios externos siguen con sus MCP actuales. Crosswalk, enriquecimiento y extracción se exponen en un MCP propio nuevo, en una fase futura.
- **Alcance de esta rama:** solo la plataforma base. Agente, pipeline como run y extracción de dominio quedan para ramas siguientes.
- **Dependencias:** `pyproject.toml` + pip, con extras, en el `.venv` actual.
- **Documentación:** Markdown en `docs/platform/` y ADRs en `docs/adr/`. El sitio mkdocs no se toca, salvo el `nav` de los tests nuevos.
- **Desarrollo:** todo corre en Docker Compose (`postgres`, `migrate`, `api`, `worker`), con bind-mount del código para recargar.

**Invariante en todas las fases:** `core/` no se modifica en esta rama. `make up`, `langgraph dev` y `pytest tests/unit` siguen funcionando igual.

---

## Paso 0: ramas (sin push)

1. `git switch develop && git merge --no-ff feature/error_handling` (es local; `develop` ya es ancestro, así que no hay conflictos).
2. `git switch -c feature/platform-base`.
3. No hago commits ni push salvo que me lo pidas. Al final de cada paso propongo un mensaje de commit (Conventional Commits).

## Estructura que se agrega (`core/` queda intacto)

```
pyproject.toml                       # extras: platform, dev
docker-compose.platform.yml          # postgres, migrate, api, worker (separado: `make up` no lo levanta)
deploy/docker/app.Dockerfile         # una sola imagen para api y worker
alembic.ini
apps/
  api/      main.py (create_app) · deps.py · middleware.py (CSRF/Origin) · sse.py · cli.py
            routes/ health.py · auth.py (/api/auth/*) · runs.py (/api/runs/*, SSE) · admin.py (/api/admin/*)
  worker/   main.py (importa queue_app + tasks) · tasks.py (diagnostic_run)
  web/      views/ auth.py · home.py · runs.py · admin.py      # routers HTML; los monta apps/api
            templates/ base.html · partials/ · auth/ · runs/ · admin/ · errors/
            static/ css/app.css · vendor/htmx-2.x.min.js · vendor/htmx-ext-sse.js (versión fijada)
            rendering.py                                       # Jinja2Templates + contexto común (current_user, permisos)
packages/
  platform/ config.py (pydantic-settings) · queue.py (Procrastinate App)
            db/ base.py · session.py · models/ (auth, rbac, runs, audit) · migrations/ (alembic env + versions)
            auth/ models.py (CurrentUser) · passwords.py · service.py · dependencies.py
            rbac/ permissions.py (catálogo de códigos) · service.py
            runs/ models.py (RunEvent Pydantic) · service.py · notify.py (LISTEN/NOTIFY)
            audit/ service.py
docs/platform/  README · arquitectura · api · worker · runs-y-eventos · auth-rbac · web · base-de-datos · desarrollo
docs/adr/       0001-monorepo-incremental · 0002-jinja-htmx · 0003-procrastinate · 0004-sesiones-postgres
tests/unit/platform/ · tests/integration/platform/   (con README.md agregado al nav de mkdocs.yml)
```

Los imports quedan como `from packages.platform... import`, `apps.api...` y `apps.worker.main.app`, igual que en `backend.md`. La carpeta `packages/` nunca se agrega sola al `sys.path`, porque `platform` taparía el módulo de la stdlib.

---

## Paso 1: empaquetado y configuración
- `pyproject.toml` con setuptools y `packages.find` sobre `apps*`, `packages*` y `core*`. El pipeline sigue usando `requirements.txt` hasta que se empaquete en una fase futura.
  - Extra `platform`: `fastapi`, `uvicorn[standard]`, `jinja2`, `python-multipart`, `sqlalchemy[asyncio]` (2.0.49, ya presente), `alembic`, `psycopg[binary,pool]`, `procrastinate`, `pwdlib[argon2]`, `pydantic-settings` (ya presente) y `watchfiles`.
  - Extra `dev`: `pytest`, `pytest-asyncio`, `httpx`.
  - Las versiones se fijan con `==`.
- `packages/platform/config.py` define `Settings`:
  - Base de datos: `APP_DATABASE_URL`. Uso el prefijo `APP_` porque `.env` ya tiene `PG_*`.
  - Sesión: `SESSION_TTL_HOURS` y `SESSION_COOKIE_SECURE`.
  - Seguridad: `APP_ALLOWED_ORIGIN` y `INVITE_TTL_HOURS`.
  - Login: `LOGIN_RATE_LIMIT`.
  - Las variables se documentan en `.env.example`.
- `pip install -e ".[platform,dev]"` en el `.venv`. Hay que verificar que `pytest tests/unit` siga pasando sin cambios.

## Paso 2: Postgres, modelos y migraciones
- `docker-compose.platform.yml`:
  - `postgres` (`pgvector/pgvector:pg17`, volumen, healthcheck, puerto de host **5433** para no chocar con el Postgres de DSpace).
  - `migrate`: un servicio de una sola ejecución que corre `alembic upgrade head`.
  - `api`: `uvicorn apps.api.main:app --reload`, en el puerto 8000.
  - `worker`: `watchfiles "procrastinate --app=apps.worker.main.app worker --concurrency=2" apps packages`.
  - `api` y `worker` usan la misma imagen, montan el código y arrancan con `depends_on` sobre `migrate` completado.
- Schemas: las tablas de la app van en `app` y Procrastinate en `procrastinate` (con `search_path` en su connector). El schema `langgraph` queda reservado para el checkpointer de la fase 2.
- Modelos SQLAlchemy 2.0 async, tal como están en `auth.md` §4:
  - Autenticación: `users`, `auth_identities`, `user_sessions` y `auth_action_tokens`.
  - RBAC: `roles`, `permissions`, `user_roles` y `role_permissions`.
  - Runs:
    - `runs`: `id`, `kind`, `status`, `created_by`, `input` jsonb, `error`, timestamps y `thread_id` nullable, este último para la fase 2.
    - `run_events`: `id` bigserial, `run_id`, `type`, `payload` jsonb y `created_at`.
  - Auditoría: `audit_events`.
- Migraciones Alembic:
  - `0001`: schema `app` y tablas.
  - `0002`: el SQL de Procrastinate, tomado de `procrastinate.schema.SchemaManager`. Las actualizaciones futuras de Procrastinate entran como migraciones Alembic nuevas.
  - `0003`: seed idempotente del catálogo de permisos (`packages/platform/rbac/permissions.py`) y de los roles del sistema (`admin`, `catalogador`, `revisor`). No crea ningún usuario.

## Paso 3: autenticación y RBAC (`packages/platform/auth`, `rbac`), según `auth.md`
- Contraseñas con Argon2id (`pwdlib`). Sesión opaca con `secrets.token_urlsafe(32)`, de la que solo se guarda el SHA-256. La cookie es `session_id` con `HttpOnly; SameSite=Lax; Secure` (configurable en desarrollo).
- `get_current_user()` arma un `CurrentUser` inmutable con permisos frescos en cada request. `require_permission(code)` es una dependency factory. Ningún código compara nombres de rol.
- Login: mensaje genérico, verificación Argon2 *dummy* cuando el usuario no existe, y rate limit por IP + bloqueo progresivo por cuenta (en memoria del proceso `api`, documentado como limitación).
- Alta por invitación: el admin crea al usuario y la UI muestra un link `/set-password?token=…` de un solo uso. No hay SMTP en esta fase. También están el cambio de contraseña y el logout, que revoca la sesión.
- Middleware CSRF: en requests mutantes, `Origin`/`Referer` tiene que coincidir con `APP_ALLOWED_ORIGIN`.
- CLI `python -m apps.api.cli create-admin --email …`: es idempotente y pide la contraseña por prompt.
- Auditoría de login OK/fallido, invitaciones, cambios de rol y logout.

## Paso 4: API (`apps/api`)
- `create_app()`: monta `/api/*` (JSON) y los routers HTML de `apps.web.views`, sirve `/static` desde `apps/web/static` y registra handlers de 401/403/404. Si el cliente pide HTML, el 401 redirige a `/login`.
- Endpoints JSON:
  - `GET /api/health`.
  - Auth: `POST /api/auth/login|logout` y `GET /api/auth/me`.
  - Runs: `POST /api/runs/diagnostic` y `GET /api/runs`, que filtra por `created_by` salvo que el usuario tenga `runs:view_all`. También `GET /api/runs/{id}`.
  - `GET /api/runs/{id}/events` (SSE).
  - Admin: `GET|POST /api/admin/users`, `POST /api/admin/users/{id}/roles|deactivate|invite`.
- SSE (`apps/api/sse.py`):
  - Al conectar, reproduce los eventos con `id > Last-Event-ID` y después hace `LISTEN run_events` con una conexión psycopg async dedicada. Manda un heartbeat cada 15 s y cierra cuando el run termina.
  - El `id` de cada evento SSE es `run_events.id`, así que el navegador puede reanudar solo.

## Paso 5: worker (`apps/worker`) y runtime de runs
- `packages/platform/queue.py`: un único `procrastinate.App(connector=PsycopgConnector(...))`, que importan tanto `api` como `worker`.
- `packages/platform/runs/service.py` es la API que usarán todas las fases:
  - `create_run`, `mark_running`, `append_event` (inserta y hace `pg_notify('run_events', run_id)` en la misma transacción), `finish_run` y `fail_run`.
- `apps/worker/tasks.py: diagnostic_run(run_id, user_id, steps)`:
  1. Recarga el usuario y sus permisos desde la base (el job solo lleva `user_id`).
  2. Emite N eventos `progress` y después `completed`. Si recibe `fail=True`, ejercita el camino de error.
  - Sirve para validar de punta a punta la cola, los eventos, el SSE y la reconexión sin depender del pipeline. Lo reemplaza `bulk_import_run` en la fase 2.
- El encolado se hace con `defer_async(..., lock=f"run:{run_id}")`. Se documenta el *graceful shutdown* y que no hay reintento automático (los reintentos los decide cada tarea).

## Paso 6: web (`apps/web`, Jinja + HTMX)
- `base.html`: layout con navegación según permisos. HTMX y la extensión SSE se cargan desde `static/vendor`, con versión fijada y sin CDN. Agrego un `app.css` propio y chico.
- Vistas:
  - Login.
  - Inicio.
  - Runs: lista y detalle con progreso en vivo (`hx-ext="sse"` + `sse-swap`), y un botón «Ejecutar diagnóstico».
  - Admin de usuarios: listar, invitar y copiar el link, asignar roles y desactivar.
  - Cuenta: `set-password`, `change-password`.
  - Páginas 403 y 404.
- Patrón: las vistas devuelven la página completa o, si llega `HX-Request`, un parcial (`templates/partials/`). Los formularios son POST normales que también funcionan sin JS.

## Paso 7: tests
- `tests/unit/platform/` (offline, sin Docker): hashing y verificación, hash de tokens, `require_permission`, middleware de Origin, formato SSE, settings, y render de templates con `TestClient` y dependencias sobrescritas.
- `tests/integration/platform/` (marker `integration`, necesita `docker-compose.platform.yml`): flujo completo de login, sesión revocada, invitación, permisos 403, run de diagnóstico vía cola y replay SSE con `Last-Event-ID`.
- Agrego un `README.md` en cada carpeta nueva de tests y lo sumo al `nav` de `mkdocs.yml`.

## Paso 8: documentación (en español, detallada)
- `docs/platform/arquitectura.md`: procesos (`api`, `worker`, `postgres`), qué corre en cada uno, diagramas mermaid de componentes y la frontera con `core/`.
- `docs/platform/api.md`:
  - Estructura de `apps/api`, ciclo de un request (middlewares → deps → router) y cómo se resuelve `CurrentUser`.
  - Tabla de endpoints con permisos, request/response y errores.
  - Convenciones JSON vs HTML y cómo agregar un endpoint protegido, con un ejemplo.
- `docs/platform/worker.md`:
  - Qué es Procrastinate, cómo funciona por debajo (`LISTEN/NOTIFY`, `FOR UPDATE SKIP LOCKED`, estados de un job) y cómo se define y encola una tarea.
  - Locks por run, concurrencia, reintentos, shutdown, identidad en el worker y cómo inspeccionar jobs (`procrastinate shell`, SQL).
  - Un diagrama de secuencia de punta a punta.
- `docs/platform/runs-y-eventos.md`: modelo `runs`/`run_events`, estados, SSE con replay y la secuencia de reconexión. Es el contrato que reutilizará el pipeline.
- `docs/platform/auth-rbac.md`: implementación concreta, catálogo de permisos, bootstrap y flujo de invitación.
- `docs/platform/web.md`: estructura de templates, patrones HTMX y criterio para cuándo sumar una isla React.
- `docs/platform/base-de-datos.md`: schemas, Alembic y cómo crear una migración.
- `docs/platform/desarrollo.md`: targets de make, variables, troubleshooting y cómo correr los tests.
- Escribo 4 ADRs.
- Actualizo `docs/architecture/backend.md`, que todavía describe `apps/web` como SPA React + Vite.
- Propongo agregar a `CLAUDE.md` los comandos nuevos. Te muestro el diff antes de aplicarlo.

## Paso 9: Makefile (targets nuevos; `up`/`down` no cambian)
`platform-up`, `platform-down`, `platform-logs`, `platform-migrate`, `platform-create-admin` y `platform-psql`.

---

## Hoja de ruta posterior (una rama por fase, cada una con su plan aprobado)
- **F2, pipeline como run:**
  - El worker incorpora las dependencias del pipeline y `AsyncPostgresSaver` (schema `langgraph`).
  - Se crea la fachada `packages/bulk_import` (`build_graph()`, schema de input), que reexporta desde `core`.
  - Nueva tarea `bulk_import_run` que convierte el streaming del grafo en `run_events`.
  - Tabla `approval_requests` y bandeja HITL que renderiza `HitlRequest` (`core/utils/hitl.py`: evidence blocks y `fields` JSON schema) como formularios Jinja.
  - Subida de CSV.
  - `CurrentUser` por `context_schema`.
  - Se arreglan los paths hardcodeados (`core/utils/config.py:62`, `core/nodes/ingest_nodes.py:86`). El workspace va a un volumen compartido, y a S3 más adelante.
- **F3, capa de dominio (`packages/domain`):**
  - Se aprovechan funciones que ya no dependen del `State`: `CrosswalkRunner.run` (`crosswalk_nodes.py:230`), `EnrichmentChain`/`DataFrameEnricher` (`enrichment_nodes.py:101/187`), `DeduplicatorClient.detect_duplicates`, `_prepare_dataframe`/`_write_saf` (`saf_node.py`) y `run_import_process` (`dspace_import_client.py`).
  - Hay que extraer la extracción de PDFs, que hoy vive dentro de `pdf_ingest_node`.
  - Los nodos pasan a ser adaptadores. También hay que cortar la dependencia de `core` hacia `mcps.dspace_mcp`.
- **F4, agente:**
  - Supervisor con `create_agent` y subagentes.
  - Los MCP pasan de SSE a Streamable HTTP.
  - Nuevo MCP propio (crosswalk, enriquecimiento, extracción) sobre `packages/domain`.
  - `tool_registry` + middleware de permisos en 3 capas.
  - Tools `start_bulk_import` y `get_import_status`.
  - Vista de chat con SSE.
- **F5, consolidación:**
  - Renombrar `core` → `packages/bulk_import`: unos 350 imports, 103 `patch("core.…")` y `langgraph.json`.
  - Mover `mcps` → `services/mcps`.
  - Quitar `langgraph_supervisor`, el checkpointer SQLite y Chroma (→ pgvector). Pasar a S3 con boto3.

---

## Verificación
1. `pytest tests/unit -m "not eval and not llm_eval"`: tienen que pasar los tests existentes y los nuevos de `tests/unit/platform`.
2. `make platform-up` → `postgres` healthy, `migrate` sale con 0, `api` responde `GET /api/health` y el `worker` queda escuchando.
3. `make platform-create-admin`, y después en el navegador integrado:
   1. Login y navegación según permisos.
   2. Invitar un usuario con rol `catalogador` y completar su `set-password`.
   3. Que ese usuario reciba 403 en admin.
   4. Lanzar un run de diagnóstico y ver el progreso en vivo. Recargar la página a mitad del run y confirmar que los eventos se reproducen sin perderse.
   5. Probar un run con `fail=True`.
   6. Logout, y verificar que la cookie vieja da 401.
4. `pytest tests/integration/platform`: te lo pido antes de correrlo, porque son tests de integración.
5. `mkdocs build --strict`.
6. Que `core` no se rompió: `git diff develop -- core/` vacío y `langgraph dev` sigue cargando el grafo `supervisor`.
