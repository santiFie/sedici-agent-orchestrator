# API (`apps/api`)

[← Índice](README.md)

El proceso `api` es una aplicación **FastAPI** que sirve tres cosas desde el mismo origen (`http://localhost:8010` en desarrollo):

| Prefijo | Qué sirve | Formato | Definido en |
|---|---|---|---|
| `/api/*` | API JSON (también la documentación OpenAPI en `/api/docs`) | JSON / SSE | `apps/api/routes/` |
| `/`, `/runs`, `/admin/...` | Páginas para el navegador | HTML (Jinja) / SSE | `apps/web/views/` |
| `/static/*` | CSS, JS y HTMX vendorizado | archivos | `apps/web/static/` |

## 1. Estructura

```
apps/api/
  main.py         create_app(): middlewares, routers, estáticos, handlers de error, lifespan
  deps.py         utilidades de request: IP, cookie de sesión, ¿es HTML?, throttle del login
  middleware.py   OriginCheckMiddleware (protección CSRF)
  flows.py        casos de uso compartidos por la API JSON y las vistas web
  sse.py          algoritmo de streaming de eventos de un run
  cli.py          comandos de administración (create-admin)
  routes/
    health.py     GET  /api/health
    auth.py       POST /api/auth/login · POST /api/auth/logout · GET /api/auth/me
    runs.py       /api/runs ...
    admin.py      /api/admin ...
```

## 2. Arranque y apagado (`lifespan`)

`apps/api/main.py` define un `lifespan`:

1. **Al arrancar** abre el pool de conexiones de Procrastinate (`queue_app.open_async()`). La api lo necesita **solo para encolar**: no ejecuta tareas.
2. El engine de SQLAlchemy se crea la primera vez que alguien pide una sesión (`packages/platform/db/session.py`).
3. **Al apagar** cierra el pool de Procrastinate y el de SQLAlchemy (`dispose_engine()`).

Las migraciones **no** corren en el arranque de la api. Las aplica el servicio `migrate` antes de que arranquen `api` y `worker` (ver [base-de-datos.md](base-de-datos.md)).

## 3. Recorrido de una request

```mermaid
sequenceDiagram
  participant C as Cliente
  participant M as OriginCheckMiddleware
  participant R as Router / vista
  participant D as Dependencias
  participant F as flows.py
  participant DB as PostgreSQL

  C->>M: POST /api/runs/diagnostic (cookie + Origin)
  alt método mutante y Origin ≠ APP_ALLOWED_ORIGIN
    M-->>C: 403 (CSRF)
  end
  M->>R: request
  R->>D: get_db() → AsyncSession
  R->>D: require_permission("runs:diagnostic.run")
  D->>D: get_current_user → get_optional_user
  D->>DB: SELECT user_sessions WHERE token_hash = sha256(cookie)
  D->>DB: SELECT permisos efectivos (roles → permisos)
  alt sin sesión válida
    D-->>C: 401 (JSON) o 303 → /login (HTML)
  else sin el permiso
    D-->>C: 403
  end
  R->>F: launch_diagnostic(db, user, ...)
  F->>DB: INSERT ... ; COMMIT
  F-->>R: Run
  R-->>C: 202 + RunOut
```

### 3.1 Middleware CSRF (`OriginCheckMiddleware`)

- Se aplica a `POST`, `PUT`, `PATCH` y `DELETE`. `GET`, `HEAD`, `OPTIONS` y `TRACE` pasan sin chequeo.
- Toma el origen del header `Origin`. Si falta (o vale `null`), usa el origen de `Referer`.
- Si no coincide **exactamente** con `APP_ALLOWED_ORIGIN`, responde `403` sin llegar al endpoint.
- Es la segunda capa de defensa. La primera es la cookie con `SameSite=Lax`, que el navegador no manda en POSTs iniciados desde otro sitio.
- Está escrito como middleware ASGI puro, no como `BaseHTTPMiddleware`, para no interferir con las respuestas en streaming (SSE).

> **Clientes fuera del navegador** (curl, scripts, tests): tienen que mandar `Origin: http://localhost:8010` en toda request mutante, incluido el login.

### 3.2 Dependencias de autenticación

Viven en `packages/platform/auth/dependencies.py` y son la **única** forma de obtener el usuario:

| Dependencia | Devuelve | Si falla |
|---|---|---|
| `get_db()` | `AsyncSession` nueva por request | — |
| `get_optional_user()` | `CurrentUser` o `None`. Lo cachea en `request.state.current_user`, de donde lo leen los templates. | — |
| `get_current_user()` | `CurrentUser` | `401` |
| `require_permission(code)` | `CurrentUser` con ese permiso | `401` / `403` |

`CurrentUser` es inmutable (`id`, `email`, `full_name`, `roles`, `permissions`) y **se recalcula en cada request** a partir de la cookie. Por eso quitarle un rol a alguien o desactivarlo tiene efecto en su request siguiente.

### 3.3 Transacciones

- Cada request recibe una sesión de SQLAlchemy propia (`get_db`).
- **No hay commit automático:** lo hace el flujo (`flows.py`) al final de la operación. Así una operación y su evento de auditoría se confirman juntos o no se confirma ninguno.
- Los servicios de `packages/platform` hacen `flush()` (para obtener ids) pero nunca `commit()`.

### 3.4 Errores: JSON vs. HTML

Los handlers de `create_app()` deciden el formato con `wants_html(request)`:

| Situación | Ruta `/api/*` | Página HTML |
|---|---|---|
| `401` | `{"detail": "No autenticado"}` | `303` → `/login?next=<ruta>` (con HTMX: `204` + `HX-Redirect`) |
| `403` | `{"detail": "Falta el permiso ..."}` | template `errors/403.html` |
| `404` | `{"detail": "Not Found"}` | template `errors/404.html` |
| `422` (validación) | lista de errores de Pydantic | template de error genérico |
| Excepción no controlada | `500 {"detail": "Error interno"}` + log con traceback | template de error genérico |

Los errores esperables de negocio (email duplicado, link vencido, etc.) se lanzan como `FlowError(mensaje, status_code)` en `flows.py`. Cada router los convierte en `HTTPException` y cada vista los muestra en la misma página con el mensaje.

## 4. Referencia de endpoints JSON

Todas las rutas llevan el prefijo `/api`. Los schemas completos están en `/api/docs` (Swagger UI) con la plataforma levantada.

### Salud

| Método | Ruta | Permiso | Respuesta |
|---|---|---|---|
| GET | `/health` | — | `{"status": "ok", "database": "ok"}`. Si la base no responde, devuelve 500. |

### Autenticación

| Método | Ruta | Permiso | Body | Respuesta |
|---|---|---|---|---|
| POST | `/auth/login` | — | `{"email", "password"}` | `200` + `MeOut` + `Set-Cookie: session_id`. Con credenciales inválidas, `401 "Credenciales inválidas."` (mismo mensaje exista o no la cuenta). Bloqueado, `429`. |
| POST | `/auth/logout` | — | — | `204`. Revoca la sesión en la base y borra la cookie. |
| GET | `/auth/me` | sesión | — | `MeOut`: `id`, `email`, `full_name`, `roles[]`, `permissions[]` |

### Runs

| Método | Ruta | Permiso | Body / params | Respuesta |
|---|---|---|---|---|
| POST | `/runs/diagnostic` | `runs:diagnostic.run` | `{"steps": 1..60, "fail": false}` | `202` + `RunOut` (status `queued`) |
| GET | `/runs` | sesión | — | `RunOut[]`: solo los propios, o todos si tenés `runs:view_all` |
| GET | `/runs/{id}` | sesión + visibilidad | — | `RunOut` + `events[]`. `404` si no existe **o** no podés verlo, así no se revela que existe. |
| GET | `/runs/{id}/events` | sesión + visibilidad | `?after=<id>` o header `Last-Event-ID` | `text/event-stream` (ver [runs-y-eventos.md](runs-y-eventos.md)) |

### Importaciones

Ver [importaciones.md](importaciones.md).

| Método | Ruta | Permiso | Body / params | Respuesta |
|---|---|---|---|---|
| POST | `/imports` | `workflow:bulk_import.run` | `multipart/form-data`: `source_name`, `dspace_collection`, `input_source_type`, `source_csv`, `repository_csv`, `minio_bucket`, `minio_prefix`, `enrichment_enabled`, `umbral_seguro`, `umbral_revision`, `import_exclude_bitstreams` | `202` + `RunOut`. `422` si los parámetros o los CSV no pasan la validación; `413` si un archivo supera `APP_MAX_UPLOAD_MB` |
| POST | `/runs/{id}/cancel` | `workflow:bulk_import.run` + visibilidad | — | `RunOut` (`cancelled`). `409` si el run no está en `waiting_approval` |
| POST | `/runs/{id}/resume` | `workflow:bulk_import.run` + visibilidad | — | `202` + `RunOut` (`queued`). `409` si el run no es retomable |
| GET | `/runs/{id}/artifacts` | visibilidad | — | `ArtifactOut[]`: `key`, `label`, `filename`, `size`, `url` |
| GET | `/runs/{id}/artifacts/{key}` | visibilidad | `key` ∈ `dedup`, `pending`, `sedici_ready`, `saf`, `mapfile` | El archivo (el SAF, comprimido en ZIP) |

### Bandeja HITL

Ver [hitl.md](hitl.md).

| Método | Ruta | Permiso | Body | Respuesta |
|---|---|---|---|---|
| GET | `/approvals` | sesión | — | `ApprovalOut[]`: pendientes que podés resolver |
| GET | `/approvals/{id}` | visibilidad del run | — | `ApprovalDetailOut`: incluye el `HitlRequest` en `payload` y `can_resolve` |
| POST | `/approvals/{id}/resolve` | permiso del `kind` + visibilidad | `{"option_id", "values": {}}` (contrato `HitlResponse`) | `202` + `RunOut` (`queued`). `422` si los valores no respetan el schema de la opción o si se envía una ruta en un campo `format: file-path` (se resuelven desde la web); `409` si ya no está pendiente |

### Administración

Todas exigen `admin:users.manage`.

| Método | Ruta | Body | Respuesta |
|---|---|---|---|
| GET | `/admin/roles` | — | `RoleOut[]` con sus permisos |
| GET | `/admin/users` | — | `UserOut[]` |
| POST | `/admin/users` | `{"email", "full_name", "role_ids": []}` | `201` + `{user, set_password_url}`. El link es de un solo uso. `409` si el email ya existe. |
| POST | `/admin/users/{id}/invite` | — | Link nuevo. Invalida los anteriores sin usar. |
| POST | `/admin/users/{id}/roles` | `{"role_ids": []}` | `UserOut`. Reemplaza los roles. `400` si te quitarías a vos mismo `admin:users.manage`. |
| POST | `/admin/users/{id}/deactivate` | — | `UserOut`. Revoca todas sus sesiones. `400` si sos vos mismo. |
| POST | `/admin/users/{id}/activate` | — | `UserOut` |

### Ejemplo con curl

```bash
O='Origin: http://localhost:8010'
curl -c cookies.txt -H "$O" -H 'content-type: application/json' \
  -X POST localhost:8010/api/auth/login -d '{"email":"admin@sedici.test","password":"..."}'
curl -b cookies.txt -H "$O" -H 'content-type: application/json' \
  -X POST localhost:8010/api/runs/diagnostic -d '{"steps":5}'
curl -N -b cookies.txt localhost:8010/api/runs/<id>/events
```

## 5. Cómo agregar un endpoint protegido

Ejemplo: un endpoint que cancela un run.

1. **Permiso.** Si hace falta uno nuevo, se suma en `packages/platform/rbac/permissions.py` (`RUNS_CANCEL = "runs:cancel"`) junto con su descripción en `PERMISSIONS` y, si corresponde, en algún rol de `SYSTEM_ROLES`. Después se crea una migración que llame a `seed_permissions(op.get_bind())` (ver [base-de-datos.md](base-de-datos.md)).
2. **Servicio**, si toca la base: en `packages/platform/runs/service.py`, sin `commit`.
3. **Flujo** en `apps/api/flows.py`: validaciones, llamada al servicio, auditoría y `commit`. Los errores esperables van como `FlowError`.
4. **Router JSON** en `apps/api/routes/runs.py`:

   ```python
   @router.post("/{run_id}/cancel", response_model=RunOut)
   async def cancel_run(
       run_id: uuid.UUID,
       db: AsyncSession = Depends(get_db),
       user: CurrentUser = Depends(require_permission(RUNS_CANCEL)),
   ) -> RunOut:
       try:
           run = await flows.cancel_run(db, user=user, run_id=run_id)
       except flows.FlowError as exc:
           raise _http_error(exc) from exc
       return RunOut.model_validate(run, from_attributes=True)
   ```

5. **Vista web**, si la acción tiene botón: en `apps/web/views/runs.py`, llamando al **mismo** flujo.
6. **Tests:**
   - Unitario: permiso faltante → 403, en `tests/unit/platform/`.
   - Integración: el comportamiento real, en `tests/integration/platform/`.

Reglas:

- **Nunca** preguntar por nombres de rol (`"admin" in user.roles`). Siempre por permisos.
- Si un recurso no se puede ver, responder `404`, no `403`.
- La autorización la decide el servidor. Que la web oculte un botón es solo usabilidad.

## 6. Configuración

`packages/platform/config.py` (`Settings`, prefijo `APP_`). La lista completa está en `.env.example`. Las variables principales para la api:

| Variable | Default | Uso |
|---|---|---|
| `APP_DATABASE_URL` | `postgresql+psycopg://platform:platform@localhost:5433/platform` | Base de datos (en Docker apunta a `postgres:5432`) |
| `APP_ALLOWED_ORIGIN` | `http://localhost:8010` | Origen aceptado por el middleware CSRF |
| `APP_SESSION_TTL_HOURS` | `8` | Duración de la sesión |
| `APP_SESSION_COOKIE_SECURE` | `false` | `true` en producción (HTTPS) |
| `APP_INVITE_TTL_HOURS` | `48` | Vigencia del link de invitación |
| `APP_LOGIN_MAX_ATTEMPTS_PER_IP_PER_MINUTE` | `5` (`120` en el compose de desarrollo) | Rate limit del login |

## 7. Limitaciones conocidas

- **Rate limit del login en memoria:** cada réplica de la api tiene su propio contador. Alcanza con una réplica. Para escalar, el estado tiene que pasar a Postgres.
- **Sin SMTP:** las invitaciones se entregan copiando el link desde la UI.
- **Reset de contraseña:** el token existe en el modelo (`password_reset`), pero todavía no hay pantalla de "olvidé mi contraseña". Por ahora un admin genera un link nuevo desde **Usuarios → Nuevo link**.
