# Desarrollo local

[← Índice](README.md)

## 1. Requisitos

- Docker con Compose v2.
- El `.venv` del proyecto, para tests y comandos desde el host:

  ```bash
  source .venv/bin/activate
  pip install -e ".[platform,dev]"
  ```

  `pyproject.toml` declara los extras `platform` (FastAPI, SQLAlchemy, Alembic, Procrastinate, psycopg, pwdlib...) y `dev` (pytest, pytest-asyncio, httpx). Las dependencias del pipeline siguen en `requirements.txt`.

## 2. Levantar la plataforma

```bash
make platform-up                 # build de las dos imágenes + postgres + migrate + api + worker + worker-pipeline
make platform-create-admin-dev   # admin de desarrollo (credenciales en .env.example)
```

Abrir http://localhost:8010 e iniciar sesión con `APP_DEV_ADMIN_EMAIL` / `APP_DEV_ADMIN_PASSWORD` de `.env.example`.

> El primer `make platform-up` tarda varios minutos: la imagen del worker-pipeline instala las dependencias del pipeline (unos 3 GB, con torch para CPU). Después, esa capa queda cacheada y solo se reconstruye si cambia `requirements.txt`.

**Recorrido rápido para verificar que todo anda:**

1. Ir a **Ejecuciones** → *Run de diagnóstico* → **Ejecutar**. La barra de progreso avanza un paso por segundo.
2. Recargar la página a mitad del run: los eventos ya ocurridos siguen ahí y el vivo continúa.
3. Repetir con **Simular una falla**: el run termina en `Fallido` con el mensaje de error.
4. Ir a **Usuarios** → invitar a alguien con rol `catalogador` → abrir el link en una ventana privada → definir la contraseña → entrar. Ese usuario no ve **Usuarios** y recibe 403 si entra por URL.

`make platform-up` es independiente de `make up`: no levanta DSpace, MCPs ni `langgraph dev`, y viceversa. Se pueden tener los dos stacks levantados a la vez (la api usa el puerto **8010** porque el 8000 es del deduplicador).

### Para correr una importación real

El worker-pipeline necesita los servicios que levanta `make up` (DSpace, deduplicador, extractor de metadatos, MinIO) y las claves de los LLM:

1. `make up` en otra terminal.
2. Completar el `.env` con las variables de [`.env.pipeline.example`](../../.env.pipeline.example). El worker-pipeline lee el `.env` (claves y credenciales), pero las **URLs** de los servicios las toma de `PIPELINE_*` (por defecto `host.docker.internal` con los puertos de `make up`): el `.env` usa `localhost` porque lo lee `langgraph dev` en el host.
3. En la web, **Importar** → completar el formulario → seguir el run en vivo. Cuando el pipeline necesita una decisión, aparece en **Bandeja**.

## 3. Comandos

| Comando | Qué hace |
|---|---|
| `make platform-up` | Construye la imagen, aplica migraciones y levanta todo |
| `make platform-down` | Detiene y borra los contenedores (el volumen de datos queda) |
| `make platform-logs` | Logs en vivo de `api`, `worker` y `worker-pipeline` |
| `make platform-migrate` | Aplica las migraciones pendientes |
| `make platform-create-admin ADMIN_EMAIL=... ADMIN_NAME="..."` | Crea un admin (pide la contraseña) |
| `make platform-create-admin-dev` | Crea o resetea el admin de desarrollo |
| `make platform-psql` | Consola `psql` |
| `make platform-test` | Tests unitarios + de integración de la plataforma |

## 4. Servicios de `docker-compose.platform.yml`

| Servicio | Imagen | Puerto host | Comando |
|---|---|---|---|
| `postgres` | `pgvector/pgvector:pg17` | 5433 | — |
| `migrate` | `sedici-platform-app:dev` | — | `alembic upgrade head` (y termina) |
| `api` | `sedici-platform-app:dev` (imagen 1) | 8010 | `uvicorn apps.api.main:app --reload` |
| `worker` | `sedici-platform-app:dev` (imagen 1) | — | `watchfiles "procrastinate ... worker --queues=runs,maintenance" apps packages` |
| `worker-pipeline` | `sedici-platform-pipeline:dev` (imagen 2) | — | `watchfiles "procrastinate --app=apps.worker.pipeline_main.app worker --queues=bulk_import --concurrency=1" apps packages core` |

- **Dos imágenes, un Dockerfile** (`deploy/docker/app.Dockerfile`): el target `platform` para `api`, `worker` y `migrate`, y el target `pipeline` para `worker-pipeline`.
- **Volumen `/data`** (`sedici-platform_platform-data`): archivos de los runs (`/data/runs/{id}/inputs|work|artifacts`), memoria episódica (`/data/shared/episodic_memory`) y caché de HuggingFace (`/data/cache/huggingface`). Lo montan la api y los dos workers.
- **Recarga automática:** `apps/`, `packages/` y `alembic.ini` se montan como volúmenes. La api se recarga sola (`--reload`) y el worker se reinicia con `watchfiles`. Solo hay que reconstruir la imagen (`make platform-up`) si cambian las dependencias de `pyproject.toml`.
- **Red Docker:** usa una subred explícita (`APP_DOCKER_SUBNET`, por defecto `10.61.0.0/24`). Con muchos proyectos Docker en la misma máquina, los pools de subredes por defecto se agotan y aparece el error *"all predefined address pools have been fully subnetted"*. Si `10.61.0.0/24` choca con otra red, se cambia la variable. Otra opción es borrar redes sin uso con `docker network prune`, sabiendo que elimina todas las redes de proyectos que no estén corriendo.

## 5. Tests

```bash
# Unitarios (offline, sin Docker): siempre
pytest tests/unit/platform -q

# Integración: requieren `make platform-up` + `make platform-create-admin-dev`
pytest tests/integration/platform -q -m integration

# Runner de importaciones: solo el Postgres de la plataforma (sin api, LLM ni DSpace)
pytest tests/integration/imports -q -m integration
```

- **Unitarios:** usan `TestClient` sin ejecutar el `lifespan` y reemplazan la sesión de base y el usuario con `dependency_overrides`. Si una vista intenta usar la base, el test falla con un mensaje explícito.
- **Integración:** hablan con la api real por HTTP. Si no responde, se marcan como `skipped`. Crean usuarios con emails aleatorios (`it-xxxx@sedici.test`).
- El compose de desarrollo sube el rate limit de login por IP a 120/min, porque todas las requests llegan desde el gateway de Docker y los tests inician muchas sesiones.

## 6. Problemas frecuentes

| Problema | Solución |
|---|---|
| `all predefined address pools have been fully subnetted` | Ver §4 (red Docker) |
| `bind: address already in use` en 5433 u 8010 | Otro proceso usa el puerto: liberarlo o cambiar el mapeo en el compose |
| `403 Origen de la request no permitido` desde curl | Agregar `-H 'Origin: http://localhost:8010'` |
| `403` CSRF desde el navegador | Entrar por `http://localhost:8010` (no `127.0.0.1`), o ajustar `APP_ALLOWED_ORIGIN` |
| El run queda en "En cola" | ¿Está corriendo el worker que corresponde? Diagnóstico: `worker`; importación: `worker-pipeline`. `make platform-logs` |
| Una importación falla en el primer nodo que llama a un servicio | URL del servicio vista desde el contenedor: revisar `PIPELINE_*` y que `make up` esté levantado |
| Una importación quedó "Interrumpido" | El worker-pipeline se reinició en medio del run (por ejemplo, `watchfiles` al cambiar el código): «Retomar» |
| `No existe el rol 'admin'` en create-admin | Faltan migraciones: `make platform-migrate` |
| Cambié dependencias y la api no arranca | `make platform-up` (reconstruye la imagen) |
| `429 Demasiados intentos` | Esperar el tiempo indicado, o reiniciar la api (el contador está en memoria) |
