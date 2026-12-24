# Implementation Plan: Clientes de crosswalk y deduplicación en `packages/clients`

**Branch**: `feature/f3-service-packages` | **Date**: 2026-12-23 | **Spec**: [spec.md](./spec.md)

## Summary

Mover a `packages/clients` cuatro piezas:

- el cliente JWT base;
- el registro de jobs;
- el cliente de crosswalk con su `CrosswalkRunner`;
- el cliente del deduplicador.

En el camino, tres cambios:

1. los clientes reciben URL y credenciales por parámetro;
2. traducen el protocolo (status HTTP, estado del job, red) a la jerarquía de la 017;
3. los clasificadores del grafo pierden su lectura del status HTTP para estos dos servicios.

Los codes que ve el operador no cambian, salvo los tres casos de D4.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: sin dependencias nuevas (`httpx`, `pydantic`)

**Storage**: registros de jobs en disco (`<salida>.job.json`); el formato no cambia

**Testing**: pytest; se adaptan los tests de `tests/unit/clients/`, `tests/unit/errors/` y
`tests/unit/nodes/` que usan las excepciones viejas; tests nuevos para la traducción del protocolo

**Target Platform**: imagen `pipeline`; la imagen 1 no cambia

**Constraints**: mismos codes y `context` (salvo D4); misma reanudación y espera (FR-006); sin
imports del pipeline en `packages/clients`

**Scale/Scope**:
- se mueven 4 módulos (unas 1.200 líneas);
- 5 módulos del pipeline cambian sus imports;
- unos 20 archivos de tests unitarios y 8 de integración se actualizan

## Constitution Check

| Principio | Estado |
|---|---|
| I. Aprobación humana | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ los nodos quedan como adaptadores; la estructura de los subgrafos no cambia |
| III. Contrato de errores | ✅ mismos codes salvo D4, que se decide acá; `ImportToDspace` no se toca |
| IV. Tests por niveles | ✅ tests unitarios offline; integración solo si el usuario la pide |
| V. Servicios encapsulados | ✅ los clientes pasan a `packages/clients`, con excepciones de negocio |
| VII. Monolito modular | ✅ la imagen 1 no lleva los clientes |
| IX. Configuración por entorno | ✅ el pipeline sigue leyendo `CROSSWALK_API_*` de su `config`; los clientes la reciben por parámetro |
| Flujo de desarrollo | ⚠️ ver Complexity Tracking |

## Decisiones

**D1. Módulos en `packages/clients`.**

| Módulo nuevo | Viene de | Contenido |
|---|---|---|
| `packages/clients/http.py` | — | Traducción común de respuestas y errores de red a la jerarquía (D3) |
| `packages/clients/jwt_rest.py` | `bulk_import/clients/base_client.py` | `JwtRestClient`, `DEFAULT_HTTP_TIMEOUT`, `read_file_bytes` |
| `packages/clients/job_record.py` | `bulk_import/clients/job_record.py` | `JobRecord`, `JobRecordStore`, `fingerprint_files`, `find_resumable_job`, `download_error_discards_job` |
| `packages/clients/crosswalk.py` | `bulk_import/clients/crosswalk_client.py` y `CrosswalkRunner` de `nodes/crosswalk_nodes.py` | `CrosswalkClient`, `CrosswalkRunner` |
| `packages/clients/deduplicator.py` | `bulk_import/clients/deduplicator_client.py` | `DeduplicatorClient`, `DESCRIPTION_MAX_LENGTH`, `parse_dedup_rejection` |

- Los archivos viejos se borran con `git mv`, para conservar el historial.
- `crosswalk_nodes._runner` y `_save_csv` se quedan en el nodo.
- `_run_crosswalk`, que solo usan los tests, se borra.

**D2. Configuración por parámetro.**

- `JwtRestClient(base_url, username, password, *, poll_interval, poll_timeout, http_timeout)`.
- Las credenciales se validan al primer pedido, no en el constructor, igual que hoy: así el error
  ocurre dentro del nodo y lo atiende su `error_handler`.
- Si faltan la URL o las credenciales, el cliente lanza `ServiceNotConfigured` (D4).
- El pipeline crea los clientes con dos fábricas nuevas en
  `packages/bulk_import/clients/backend.py`, que leen `config.CROSSWALK_API_*`:
  - `crosswalk_client(**opciones)`;
  - `deduplicator_client(**opciones)`.
- `CrosswalkRunner(client_factory)` recibe la fábrica. El nodo arma
  `_runner = CrosswalkRunner(crosswalk_client)`.

**D3. Traducción del protocolo** (`packages/clients/http.py`):

| Lo que pasa | Excepción |
|---|---|
| `httpx.TimeoutException` | `ServiceTimeout` |
| `httpx.NetworkError`, `httpx.RemoteProtocolError` | `ServiceUnavailable` |
| Otro `httpx.TransportError` | Se propaga sin envolver (hoy tampoco se reconoce) |
| `401`, `403` | `AuthRejected` |
| `408`, `429`, `502`, `503`, `504` | `ServiceUnavailable` |
| `404` de una ruta fija (sin `job_id`), `405` | `ProtocolMismatch` |
| `404` de un job o de su resultado (con `job_id`) | `ResourceNotFound` |
| `400` y cualquier otro `4XX` | `RequestRejected` (D4) |
| `5XX` que no es transitorio (`500`, `501`…) | `ServiceFailed` |
| `2XX` sin un campo necesario (`access`, `id`) | `ProtocolMismatch` |
| Job `FAILED` o `CANCELLED` | `ServiceFailed` |
| El job no terminó en `poll_timeout`, o el deduplicador no avanzó en `stall_timeout` con el backend respondiendo | `JobTimedOut` |

- `error_for_response(service, response, message, job_id=None) -> ServiceError` arma la
  excepción de una respuesta que no es un éxito.
- `request(...)` envuelve las llamadas de la sesión y convierte los errores de red.
- `JwtRestClient` declara `service` (`"crosswalk"`, `"deduplicator"`) y un nombre para los
  mensajes en español.
- Los flags desaparecen:
  - `timed_out` → `JobTimedOut`;
  - `missing_credentials` → `ServiceNotConfigured`;
  - `invalid_response` → `ProtocolMismatch`.
- `job_cancelled`, que el cliente usa para descartar el registro del job, pasa a ser un atributo de
  `JobTimedOut` (`job_cancelled: bool = False`). No interviene en la clasificación.
- `download_error_discards_job(exc)` decide por tipo: conserva el registro ante
  `ServiceUnavailable`, `AuthRejected` y `ServiceNotConfigured`, y lo descarta ante el resto.

**D4. Tres fallas cambian de code** (son las únicas):

| Falla | Hoy | Con la 018 | Por qué |
|---|---|---|---|
| URL o credenciales sin configurar | URL: `*_JOB_FAILED` (revisión «reintentar más tarde»); credenciales: `*_AUTH_REJECTED` | `ServiceNotConfigured` → `*_AUTH_REJECTED` (fatal) en los dos casos | Reintentar no arregla un `.env` incompleto. La descripción de `*_AUTH_REJECTED` ya dice «o no están configuradas (CROSSWALK_API_* en .env)» |
| `4XX` sin regla propia (409, 413, 422…) | `*_JOB_FAILED` (revisión) | `RequestRejected` → `*_REQUEST_INVALID` (fatal) | Es la definición de `RequestRejected` que aprobó la 017: repetir el mismo pedido da el mismo rechazo |
| El deduplicador no responde (red o `502`/`503`/`504`) cuando vence `stall_timeout` | Red: `DEDUP_JOB_TIMEOUT` sin reintento; `503`: reintento de la `RetryPolicy` y después `DEDUP_JOB_TIMEOUT` | `ServiceUnavailable` en los dos casos: se reintenta, retoma el job registrado y, si sigue sin responder, `DEDUP_SERVICE_UNAVAILABLE` | Hoy el mismo hecho da dos resultados según cómo falló la conexión. El cliente ya conserva el job porque «puede seguir vivo», y el reintento lo retoma |

- `ServiceNotConfigured(ServiceError)` es nueva, no transitoria, y entra a las tablas de crosswalk y
  deduplicador con `*_AUTH_REJECTED`.
- MinIO y el extractor la sumarán cuando migren.

**D5. `DataRejected` para el `400` del deduplicador.**

- `parse_dedup_rejection` pasa del clasificador al cliente: es conocimiento del formato de error
  del backend.
- Ante un `400` que señala un archivo, o cuyo mensaje empieza con «Faltan metadatos
  obligatorios», el cliente lanza `DataRejected(RequestRejected)` con `file`, `row`, `field` y
  `backend_message`.
- Con cualquier otro `400`, el cliente lanza `RequestRejected`.
- La tabla del deduplicador suma `DataRejected: "DEDUP_DATA_REJECTED"`.
- El clasificador de `Deduplicate` agrega al `context` los cuatro atributos de `DataRejected`, si
  la excepción los trae.
- **Diferencia con hoy:** `DEDUP_REQUEST_INVALID` (fatal) deja de llevar `backend_message`
  parseado en el `context`. El texto crudo del backend sigue en `detail`.

**D6. Clasificadores sin lectura del protocolo.**

`crosswalk_classifier` y `classify_deduplicate` quedan así:

1. `NodeTimeoutError` → `*_JOB_TIMEOUT`.
2. `ServiceError` → `classify_service_error`, con el `context` del nodo.
3. Cualquier otra excepción → `None`.

Se borran `_is_auth_error`, `_is_protocol_error`, la parte de `timed_out` de `_is_job_timeout` y
las ramas de `CrosswalkApiError` y `DeduplicatorApiError`. `classify_pdf_ingest` no cambia (022).

**D7. `is_transient` del grafo queda como reexport.** `packages/bulk_import/errors/transient.py`
pierde la rama de `JwtRestClientError`:

- `is_transient` pasa a ser el de `packages.clients`;
- `is_pdf_transient` se queda hasta la 022.

**D8. Loggers capturados.** `CAPTURED_LOGGERS` del runner pasa a
`("packages.bulk_import", "packages.clients", "packages.transforms", "mcps")`, con test en
`tests/unit/platform/test_pipeline_events.py`.

**D9. Test de codes emitidos.** `test_every_catalog_code_is_emitted`
(`tests/unit/errors/test_error_contract.py`) suma los codes de `SERVICE_CODES` a los que busca en
el código. Sin eso, los codes de crosswalk y deduplicación quedarían «sin emisor» al dejar de
aparecer en `Classification("…")`.

**D10. Reanudación y espera sin cambios.** Se conserva la misma lógica, con las excepciones
nuevas en lugar de las viejas:

- `find_resumable_job`;
- la segunda oportunidad del crosswalk tras un timeout (`timed_out_once`);
- la espera por progreso, `stall_timeout` y `estimate_stall_timeout`;
- la cancelación con `PATCH`, incluida la protección con `asyncio.shield` ante `CancelledError`;
- el `heartbeat` del nodo.

El polling del deduplicador sigue tolerando la falta de respuesta hasta `stall_timeout`. Atrapa
`ServiceUnavailable` (la red ya envuelta) y los status transitorios.

## Cambios por archivo

### `packages/clients` (nuevos o movidos)

- `errors.py`: `ServiceNotConfigured`, `DataRejected` y `job_cancelled` en `JobTimedOut`.
- `http.py`, `jwt_rest.py`, `job_record.py`, `crosswalk.py` y `deduplicator.py` (D1–D5).
- `__init__.py` y `README.md`: las clases nuevas.

### Pipeline

- `bulk_import/clients/backend.py` (nuevo): fábricas de D2.
- `bulk_import/clients/{base_client,crosswalk_client,deduplicator_client,job_record}.py`: se
  mueven (D1).
- `nodes/crosswalk_nodes.py`, `nodes/dedup_node.py`, `nodes/source_to_generic/helpers.py` y
  `nodes/import_node.py` (`fingerprint_files`): imports y fábricas.
- `errors/classifiers.py` (D5, D6), `errors/service_codes.py` (D4, D5), `errors/transient.py` (D7)
  y el comentario de `errors/context.py` sobre `DedupContext`.

### Plataforma

- `apps/worker/pipeline_runner.py`: D8.

### Tests

- **Se adaptan a las excepciones nuevas**, mismos escenarios:
  - `tests/unit/clients/`: crosswalk, deduplicador, JWT HTTP, `job_record`, reanudación,
    deadline de polling y progreso;
  - `tests/unit/errors/`: `test_escalation`, `test_error_contract`, `test_handler_keep_alive` y
    `test_escalation_graph`;
  - `tests/unit/test_pipeline_gates.py`;
  - `tests/unit/nodes/`: `test_crosswalk_nodes` y `test_map_to_sedici_format_node`.
- **Nuevo, `tests/unit/clients/test_http_errors.py`:** la tabla de D3, un caso por fila.
- **Se amplía `tests/unit/errors/test_service_codes.py`** con:
  - los escenarios de US2 de punta a punta (respuesta simulada → excepción → code);
  - los tres cambios de D4.
- **`tests/unit/platform/test_pipeline_events.py`:** D8.
- **`tests/integration/`:** solo imports y nombres de excepciones (no se corren).

### Documentación

- **Skill `manejo-errores`:**
  - sección «Clientes y transitoriedad»: sin `JwtRestClientError`;
  - los clientes de crosswalk y deduplicación ya están extraídos;
  - `ServiceNotConfigured` y `DataRejected` en la lista.
- **`tests/unit/clients/README.md`, `tests/unit/errors/README.md` y
  `tests/docs/pipeline_steps_evaluation.md`:** nombres de clases y módulos.
- **`specs/ROADMAP.md`:** la fila 018 enlaza la spec.

## Orden de trabajo y commits

1. `docs(specs): add spec 018 (backend tool clients)`.
2. `fix(worker): capture packages.clients and packages.transforms logs`: D8 y su test. Es
   independiente y deja todo en verde.
3. `feat(clients): add HTTP error mapping, ServiceNotConfigured and DataRejected`:
   - `http.py`, las excepciones nuevas, las entradas de la tabla y sus tests;
   - nada las usa todavía.
4. `refactor!: move crosswalk and deduplicator clients to packages/clients`. Incluye:
   - el movimiento de D1, las fábricas y los nodos;
   - los clasificadores, el reexport de `transient`;
   - D9 y todos los tests adaptados.

   No se puede partir sin dejar commits en rojo: al cambiar las excepciones cambian a la vez el
   cliente, el clasificador y sus tests. `BREAKING CHANGE`: desaparecen `CrosswalkApiError`,
   `DeduplicatorApiError` y `JwtRestClientError`.
5. `docs: document backend tool clients extraction`: skill, READMEs y roadmap.

**Verificación:**
- tests unitarios en verde en cada commit;
- el agente `code-reviewer` con este plan antes del commit 4;
- `mkdocs build --strict`;
- un run real desde la plataforma (SC-004), con el worker-pipeline reconstruido.

Los tests de integración de clientes (`tests/integration/clients/`) son la mejor prueba de D3
contra el backend real. Se corren solo si los pedís.

## Riesgos

- **R1. Un status que hoy se clasifica de una forma y con D3 de otra, sin estar en D4.**
  Mitigación: test parametrizado por escenario que compara el code esperado con el de hoy, armado
  antes del cambio a partir de `test_escalation.py`.
- **R2. Registros de jobs creados antes del cambio.** El JSON no guarda nombres de clases ni
  módulos, y `service` sigue siendo `"crosswalk"` o `"deduplicator"`: se retoman igual.
  Mitigación: el test de `job_record` lee un registro con el formato actual.
- **R3. Mensajes distintos en la bandeja.** El mensaje del `ErrorContract` pasa a ser el de la
  excepción del cliente. Mitigación: los mensajes nombran el servicio y lo que pasó, en español;
  el `context` no cambia.

## Complexity Tracking

| Desvío | Por qué | Alternativa descartada |
|---|---|---|
| Sin `/speckit-clarify`, `/speckit-tasks` ni `/speckit-analyze` | Las decisiones abiertas (D4, D5) se resuelven al revisar este plan. Los commits hacen de lista de tareas | Ciclo completo: más artefactos que decisiones |
| Commit 4 grande | Cambiar la excepción de un cliente obliga a cambiar en el mismo paso su clasificador y sus tests | Commits por cliente que dejan tests en rojo o duplican el código |
