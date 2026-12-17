# Feature Specification: Base de la plataforma

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 1. Documenta la infraestructura sobre la que se apoyan todas
las demás features de la plataforma web: empaquetado, configuración, procesos, base de datos y
migraciones.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Levantar la plataforma con un comando (Priority: P1)

Un desarrollador clona el repositorio y, con Docker instalado, levanta la base de datos, aplica
las migraciones y arranca la api y los workers con un solo comando, sin tocar el stack del
pipeline (`make up`).

**Why this priority**: sin esto ninguna otra feature de la plataforma se puede usar ni probar.

**Independent Test**: `make platform-up` en una máquina limpia deja `GET /api/health` respondiendo
200 y los workers escuchando sus colas.

**Acceptance Scenarios**:

1. **Given** una máquina con Docker y el `.env` del proyecto, **When** se ejecuta
   `make platform-up`, **Then** `postgres` queda healthy, `migrate` termina con código 0 y recién
   entonces arrancan `api`, `worker` y `worker-pipeline`.
2. **Given** la plataforma levantada, **When** se ejecuta `make up` en paralelo, **Then** los dos
   stacks conviven sin choques de puertos (api en 8010, Postgres de la plataforma en 5433).

---

### User Story 2 - Evolucionar el esquema sin perder datos (Priority: P1)

Un desarrollador cambia un modelo y genera una migración versionada que se aplica igual en
desarrollo y en cualquier otro entorno.

**Why this priority**: la base guarda usuarios, runs y checkpoints; un cambio de esquema manual
sería irreproducible.

**Independent Test**: `alembic upgrade head` seguido de `alembic check` no reporta diferencias, y
`alembic downgrade -1 && alembic upgrade head` funciona.

**Acceptance Scenarios**:

1. **Given** una base vacía, **When** se corre `make platform-migrate`, **Then** quedan creados los
   schemas `app`, `procrastinate` y `langgraph` con sus tablas y el catálogo de permisos sembrado.
2. **Given** una base ya migrada, **When** se vuelve a correr la migración, **Then** no hay cambios
   (las migraciones de seed son idempotentes).

---

### User Story 3 - Desarrollar con recarga automática (Priority: P2)

Un desarrollador edita código de `apps/` o `packages/` y ve el cambio sin reconstruir imágenes.

**Why this priority**: acelera la iteración, pero no es necesario para operar la plataforma.

**Independent Test**: modificar una vista y recargar el navegador muestra el cambio; modificar una
tarea reinicia el worker.

**Acceptance Scenarios**:

1. **Given** la plataforma levantada, **When** cambia un archivo de `apps/` o `packages/`,
   **Then** la api se recarga (`--reload`) y los workers se reinician (`watchfiles`).

### Edge Cases

- El puerto 5433 u 8010 está ocupado: el compose falla al levantar y `desarrollo.md` documenta cómo
  resolverlo.
- Muchos proyectos Docker agotan los pools de subredes: la red usa una subred explícita
  (`APP_DOCKER_SUBNET`).
- Se agregan dependencias: hay que reconstruir la imagen; la recarga automática no alcanza.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El repositorio MUST declarar las dependencias de la plataforma como extras de
  `pyproject.toml` (`platform`, `dev`) con versiones fijas, sin afectar `requirements.txt` del
  pipeline.
- **FR-002**: La configuración MUST leerse de variables de entorno con prefijo `APP_` a través de un
  objeto `Settings` único.
- **FR-003**: El sistema MUST correr en tres procesos con responsabilidades separadas: `api`,
  `worker` liviano y `worker-pipeline`, que comparten PostgreSQL y el volumen `/data`.
- **FR-004**: La api y el worker liviano MUST NOT importar `core`; solo el `worker-pipeline` lo hace.
- **FR-005**: Una sola instancia de PostgreSQL 17 MUST alojar los datos de la app (schema `app`), la
  cola (`procrastinate`) y los checkpoints (`langgraph`).
- **FR-006**: Todo cambio de esquema MUST hacerse con migraciones Alembic numeradas; la URL de la
  base MUST venir de `APP_DATABASE_URL`.
- **FR-007**: Un servicio `migrate` MUST aplicar las migraciones antes de que arranquen api y
  workers.
- **FR-008**: El Makefile MUST ofrecer `platform-up`, `platform-down`, `platform-logs`,
  `platform-migrate`, `platform-psql`, `platform-test` y los comandos de creación de admin, sin
  cambiar `make up` ni `make down`.

### Key Entities

- **Settings**: configuración de la plataforma (base, sesión, origen permitido, límites).
- **Schema `app`**: tablas propias, versionadas por Alembic (`app.alembic_version`).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Desde una máquina con Docker, la plataforma queda usable con dos comandos
  (`make platform-up` y `make platform-create-admin-dev`).
- **SC-002**: `pytest tests/unit` sigue pasando con y sin los extras de la plataforma instalados.
- **SC-003**: `tests/unit/platform/test_image_boundary.py` verifica que la imagen 1 no importa
  `core`.

## Assumptions

- Uso interno: una réplica de cada proceso alcanza.
- El stack del pipeline (`make up`) sigue siendo independiente y se levanta aparte cuando hace falta
  correr importaciones reales.
