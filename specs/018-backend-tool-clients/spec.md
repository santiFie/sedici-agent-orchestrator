# Feature Specification: Clientes de crosswalk y deduplicación en `packages/clients`

**Feature Branch**: `feature/f3-service-packages`
**Created**: 2026-12-23
**Status**: Aprobada
**Input**: Roadmap, F3, spec 018. Cliente JWT base, `JobRecordStore`, `CrosswalkRunner` y
`DeduplicatorClient` en `packages/clients`. La interpretación de los códigos HTTP del servicio
sale de los clasificadores del grafo.

## Contexto

Los clientes del backend de herramientas (crosswalk y deduplicador) viven en
`packages/bulk_import/clients/`. Tienen tres dependencias que impiden usarlos fuera del grafo:

- leen la URL y las credenciales del `config` del pipeline (`packages.bulk_import.utils.config`);
- lanzan `CrosswalkApiError` o `DeduplicatorApiError` con el status HTTP y flags
  (`timed_out`, `missing_credentials`, `invalid_response`, `job_cancelled`). El significado de
  esos datos lo decide el grafo, en `errors/classifiers.py`;
- `job_record.py` importa el criterio de transitoriedad del grafo.

La spec 017 dejó la jerarquía de excepciones de negocio y las tablas excepción → code. Esta spec
mueve los clientes a `packages/clients`, hace que traduzcan el protocolo a esa jerarquía y borra
de los clasificadores la lectura del status HTTP de estos dos servicios.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - El pipeline sigue deduplicando y mapeando igual (Priority: P1)

Una importación hace los tres crosswalks, la validación del config de la fuente y la
deduplicación como antes, incluida la reanudación de jobs (H7) y la espera por progreso del
deduplicador.

**Why this priority**: es un movimiento de código. Si cambia el resultado de un crosswalk o de una
deduplicación, la extracción rompió algo.

**Independent Test**: los tests actuales de los clientes, de reanudación y de los nodos, adaptados
a las excepciones nuevas, pasan con los mismos escenarios. Un run real desde la plataforma
termina igual que antes.

**Acceptance Scenarios**:

1. **Given** un run con los servicios levantados, **When** pasa por `MapSourceToGeneric`,
   `MapSediciToGeneric`, `Deduplicate` y `MapToSediciFormat`, **Then** genera los mismos
   artefactos que antes.
2. **Given** un job registrado junto al CSV de salida, **When** el nodo vuelve a correr con las
   mismas entradas, **Then** retoma el job en lugar de reenviarlo.

---

### User Story 2 - El operador ve los mismos codes ante las mismas fallas (Priority: P1)

Ante cada falla de estos servicios, el `ErrorContract` tiene el mismo code y el mismo `context`
que hoy. Solo cambia el texto del mensaje, que ahora escribe el cliente. Las excepciones a esto
son las fallas de D4 del plan, que la spec decide cambiar.

**Why this priority**: los codes deciden si el error se reintenta, se revisa o es fatal. Un code
distinto cambia lo que puede hacer el operador.

**Independent Test**: tests de clasificación por escenario (status HTTP o estado del job →
excepción → code) para los dos servicios.

**Acceptance Scenarios**:

1. **Given** un `503` del deduplicador, **When** se agotan los reintentos, **Then** el code es
   `DEDUP_SERVICE_UNAVAILABLE`.
2. **Given** un `400` del deduplicador que señala una fila de `csv_file2`, **When** se clasifica,
   **Then** el code es `DEDUP_DATA_REJECTED`, con el archivo, la fila y el campo en el `context`.
3. **Given** un job de crosswalk que termina `FAILED`, **When** se clasifica, **Then** el code es
   `CROSSWALK_JOB_FAILED`, con el `job_id` y las `observations` en el `context`.
4. **Given** un `401` en el login, **When** se clasifica, **Then** el code es
   `*_AUTH_REJECTED`.

---

### User Story 3 - Los clientes se pueden usar sin el pipeline (Priority: P1)

Un adaptador que no es el grafo (el agente de la F4, un script) crea un `CrosswalkClient` o un
`DeduplicatorClient` pasándole la URL y las credenciales, y recibe excepciones de
`packages.clients.errors` sin importar nada del pipeline.

**Why this priority**: es el objetivo de la F3.

**Independent Test**: el test de frontera de la 017 importa los módulos nuevos sin cargar
LangGraph ni `packages.bulk_import`.

**Acceptance Scenarios**:

1. **Given** `packages/clients` con los clientes nuevos, **When** corre el test de frontera,
   **Then** pasa.
2. **Given** un cliente creado sin credenciales, **When** hace su primer pedido, **Then** lanza
   `ServiceNotConfigured` sin llamar al servicio.

---

### User Story 4 - El log del run sigue mostrando los avisos de los clientes (Priority: P2)

Los avisos que emiten los clientes (job retomado, backend que no responde mientras se espera,
cancelación del job) siguen apareciendo en el log del run.

**Why this priority**: el runner captura los loggers por prefijo y hoy solo incluye
`packages.bulk_import` y `mcps`. Al mover los clientes, sus loggers pasan a `packages.clients.*` y
sus avisos desaparecerían del log del run sin que falle nada. Es el mismo riesgo que se resolvió en
la 016.

**Independent Test**: el test del colector de logs emite con un logger `packages.clients.*` y el
aviso aparece en los eventos del run.

**Acceptance Scenarios**:

1. **Given** un `WARNING` de un cliente durante un tramo, **When** corre en el worker-pipeline,
   **Then** aparece en el log del run.

---

### Edge Cases

- **Backend que no responde mientras se espera un job del deduplicador:** hoy la excepción depende
  de cómo no respondió. Ver D4 del plan.
- **Status 4XX sin regla propia** (409, 413, 422): hoy termina en `*_JOB_FAILED`. Ver D4.
- **URL del backend sin configurar:** hoy termina en `*_JOB_FAILED`. Ver D4.
- **`404` de un job registrado al retomarlo:** el registro se descarta y se envía un job nuevo,
  como hoy. No es un error.
- **`404` del resultado de un job `FINISHED`:** `ResourceNotFound`, que da `*_JOB_FAILED`, como
  hoy.
- **Error de `httpx` que no es transitorio** (por ejemplo, un esquema de URL no soportado): se
  propaga sin envolver y la ejecución falla, como hoy. Es un error de configuración que no se
  arregla esperando ni revisando.
- **Cancelación del nodo** (`asyncio.CancelledError`): nunca se envuelve; el deduplicador sigue
  pidiendo la cancelación del job antes de propagarla.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El cliente JWT base, `JobRecordStore` (con `JobRecord`, `fingerprint_files` y
  `find_resumable_job`), `CrosswalkClient`, `CrosswalkRunner` y `DeduplicatorClient` MUST vivir
  en `packages/clients` y cumplir su frontera.
- **FR-002**: Los clientes MUST recibir la URL y las credenciales por parámetro. El pipeline los
  crea con fábricas que leen su `config`.
- **FR-003**: Los clientes MUST traducir status HTTP, estados de job y errores de red transitorios
  de `httpx` a excepciones de `packages.clients.errors`. `CrosswalkApiError`,
  `DeduplicatorApiError` y `JwtRestClientError` MUST desaparecer.
- **FR-004**: El `400` del deduplicador que señala un CSV MUST lanzarse como `DataRejected`, con
  el archivo, la fila, el campo y el mensaje del backend como atributos.
- **FR-005**: Los clasificadores de crosswalk y deduplicación MUST NOT leer status HTTP ni flags:
  traducen por tipo con las tablas de la 017, más el `NodeTimeoutError` de su `TimeoutPolicy`.
- **FR-006**: La reanudación de jobs (H7), la espera por progreso del deduplicador y la
  cancelación de jobs al abandonarlos MUST comportarse como hoy.
- **FR-007**: El runner de la plataforma MUST capturar los avisos de `packages.clients`.
- **FR-008**: El test que exige que cada code del catálogo tenga un emisor MUST contar los codes
  de las tablas de `service_codes.py`.

### Key Entities

- **`ServiceNotConfigured`** (nueva): faltan la URL o las credenciales del servicio. No es
  transitoria.
- **`DataRejected`** (nueva, hereda de `RequestRejected`): el servicio rechazó los datos de un
  archivo, con el archivo, la fila y el campo que señala.

## Success Criteria *(mandatory)*

- **SC-001**: `pytest tests/unit -m "not eval and not llm_eval"` pasa, sin xfail nuevos.
- **SC-002**: `grep -rn "CrosswalkApiError\|DeduplicatorApiError\|JwtRestClientError"` sobre
  `packages`, `apps`, `mcps` y `tests` no encuentra nada.
- **SC-003**: `classifiers.py` no menciona `http_status`, `timed_out`, `missing_credentials` ni
  `invalid_response` para crosswalk ni deduplicación.
- **SC-004**: Un run real desde la plataforma pasa por los crosswalks y la deduplicación como
  antes, y los avisos de los clientes aparecen en su log.
- **SC-005**: `mkdocs build --strict` pasa.

## Fuera de alcance

- DSpace, MinIO, el extractor de metadatos y los enriquecedores (019–022).
- Cambiar los endpoints, el modelo de costo de `stall_timeout` o los tiempos de espera.
- Una clave de idempotencia en el backend (límite conocido de H7).
- Correr los tests de integración de `tests/integration/clients/`: se actualizan sus imports, pero
  se corren solo si el usuario lo pide.
