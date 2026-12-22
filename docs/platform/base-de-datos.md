# Base de datos y migraciones

[← Índice](README.md)

## 1. Una instancia, varios schemas

Una sola instancia de **PostgreSQL 17** (imagen `pgvector/pgvector:pg17`, que ya trae `pgvector` para fases futuras) aloja todo, separado por schemas:

| Schema | Dueño | Contenido | Desde |
|---|---|---|---|
| `app` | Alembic (nuestro código) | usuarios, sesiones, RBAC, runs, eventos, auditoría, `alembic_version` | Fase 1 |
| `procrastinate` | Procrastinate (migración `0002`) | jobs, eventos de jobs, workers | Fase 1 |
| `langgraph` | `langgraph-checkpoint-postgres` (migración `0004`) | checkpoints de los runs de importación (`thread_id = run.id`) | Fase 2 |

Así hay una sola cosa que respaldar, monitorear y actualizar, sin mezclar tablas de librerías con las nuestras.

En desarrollo, la base corre en `localhost:5433` con usuario, contraseña y nombre de base `platform`. El puerto 5433 se eligió para no chocar con el Postgres de DSpace. Los datos persisten en el volumen Docker `sedici-platform_platform-pgdata`.

## 2. Acceso desde el código

| Necesidad | Usar | Dónde |
|---|---|---|
| Endpoint o vista | `Depends(get_db)` → `AsyncSession`; commit explícito en el flujo | `packages/platform/auth/dependencies.py` |
| Worker o CLI | `async with session_scope() as session:` (commit al salir, rollback si hay una excepción) | `packages/platform/db/session.py` |
| `LISTEN` | conexión psycopg dedicada en autocommit | `packages/platform/runs/notify.py` |

- El driver es **psycopg 3** en todos los casos: SQLAlchemy async, Alembic (sync) y Procrastinate. La URL tiene el formato `postgresql+psycopg://...`; `Settings.psycopg_conninfo` la convierte para psycopg y Procrastinate.
- Los modelos usan SQLAlchemy 2.0 tipado (`Mapped[...]`) sobre `packages/platform/db/base.py::Base`, cuya `MetaData` fija `schema="app"` y una convención de nombres para constraints.

## 3. Migraciones con Alembic

- Configuración: `alembic.ini` en la raíz; entorno en `packages/platform/db/migrations/env.py`.
- La URL **no** está en `alembic.ini`: se toma de `APP_DATABASE_URL`.
- `env.py` crea el schema `app` si no existe y guarda la versión en `app.alembic_version`.
- El *autogenerate* solo compara el schema `app` (`include_name`). Ignora `procrastinate` y `langgraph`.
- En `docker-compose.platform.yml`, el servicio `migrate` ejecuta `alembic upgrade head` y termina. `api` y `worker` arrancan recién cuando sale con código 0.

### Migraciones existentes

| Rev | Contenido |
|---|---|
| `0001` | Schema inicial: tablas de `app` |
| `0002` | Schema de Procrastinate (su `schema.sql`) dentro del schema `procrastinate` |
| `0003` | Seed idempotente del catálogo de permisos y de los roles de sistema |
| `0004` | Schema `langgraph` y tablas del checkpointer (`PostgresSaver.setup()`, fuera de transacción) |
| `0005` | `approval_requests`, `runs.current_node`, `runs.resumable` y seed de `workflow:bulk_import.run` y `hitl:*` |
| `0006` | `hitl:error_review` para la revisión genérica de errores; retira `hitl:dedup_review` y `hitl:dspace_target` (sus roles reciben el nuevo) y cierra como `failed` los runs en pausa en esos HITL (spec 015) |

### Crear una migración

```bash
source .venv/bin/activate
export APP_DATABASE_URL=postgresql+psycopg://platform:platform@localhost:5433/platform

# 1. Cambiar los modelos en packages/platform/db/models/
# 2. Generar la revisión (revisar SIEMPRE el archivo generado)
alembic revision --autogenerate --rev-id 0004 -m "descripcion corta"
# 3. Aplicar y verificar que no quedan diferencias
alembic upgrade head
alembic check
# 4. Probar que se puede revertir
alembic downgrade -1 && alembic upgrade head
```

Desde Docker, `make platform-migrate` aplica las pendientes.

**Reglas:**

- Usar ids de revisión correlativos (`--rev-id 0004`) y mensajes en español.
- **Permisos nuevos:** crear una migración que llame a `seed_permissions(op.get_bind())` (ver `0003`). Es idempotente: agrega lo que falta y no pisa los cambios que un admin haya hecho en roles que no son de sistema.
- **Actualizar `langgraph-checkpoint-postgres`:** crear una revisión que vuelva a llamar a `setup_checkpointer_schema()` (`packages/platform/checkpoint`): aplica solo las migraciones nuevas de la librería. Tiene que correr fuera de la transacción de Alembic porque usa `CREATE INDEX CONCURRENTLY` (ver `0004`).
- **Actualizar Procrastinate:** su paquete trae migraciones SQL (`SchemaManager.get_migrations_path()`). Se copian a una revisión nueva de Alembic, ejecutándolas con `search_path` en `procrastinate` y con el driver crudo, como en `0002`, porque el código PL/pgSQL tiene `:` y `%` que SQLAlchemy interpretaría como parámetros.
- **Cambios en tablas con datos:** hacerlos en dos pasos (agregar la columna nueva → migrar datos → quitar la vieja en una revisión posterior), nunca un rename destructivo directo.

## 4. Consultas útiles

```bash
make platform-psql
```

```sql
-- Usuarios con sus roles
SELECT u.email, u.is_active, string_agg(r.name, ', ') AS roles
FROM app.users u LEFT JOIN app.user_roles ur ON ur.user_id = u.id LEFT JOIN app.roles r ON r.id = ur.role_id
GROUP BY u.email, u.is_active;

-- Permisos efectivos de un usuario
SELECT DISTINCT p.code FROM app.permissions p
JOIN app.role_permissions rp ON rp.permission_id = p.id
JOIN app.user_roles ur ON ur.role_id = rp.role_id
JOIN app.users u ON u.id = ur.user_id WHERE u.email = 'admin@sedici.test';

-- Últimos runs y su cantidad de eventos
SELECT r.id, r.kind, r.status, r.created_at, count(e.id) AS eventos
FROM app.runs r LEFT JOIN app.run_events e ON e.run_id = r.id
GROUP BY r.id ORDER BY r.created_at DESC LIMIT 10;

-- Sesiones activas
SELECT u.email, s.created_at, s.expires_at, s.ip_address FROM app.user_sessions s
JOIN app.users u ON u.id = s.user_id WHERE s.revoked_at IS NULL AND s.expires_at > now();
```

## 5. Reiniciar la base de desarrollo

```bash
docker compose -f docker-compose.platform.yml down -v   # borra el volumen: se pierden TODOS los datos
make platform-up                                        # recrea y migra
make platform-create-admin-dev
```
