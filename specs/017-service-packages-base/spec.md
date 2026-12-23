# Feature Specification: Base de los paquetes de servicios

**Feature Branch**: `feature/f3-service-packages`
**Created**: 2026-12-23
**Status**: Aprobada
**Input**: Roadmap, F3, spec 017. Esqueleto de `packages/clients` y `packages/transforms`;
jerarquía de excepciones que conserva la marca de transitoria para la `RetryPolicy`;
clasificadores por tipo de excepción; test que exige un código del catálogo para cada excepción
pública.

## Contexto

Hoy los clientes de servicios viven en `packages/bulk_import/clients/` y cada uno lanza su propia
excepción (`CrosswalkApiError`, `DeduplicatorApiError`, `requests.HTTPError` en DSpace,
`S3Error` en MinIO…). Los clasificadores del grafo (`errors/classifiers.py`) interpretan esas
excepciones leyendo el status HTTP, flags (`timed_out`, `missing_credentials`,
`invalid_response`) y códigos de S3. Así, la regla "un `401` es un problema de credenciales"
está escrita una vez por servicio, y un cliente que se quiera usar fuera del grafo (el MCP de
DSpace, el agente conversacional de la F4) no tiene forma de saber qué significa su propio error
sin copiar esa lógica.

La F3 invierte la responsabilidad: el cliente traduce el protocolo (HTTP, S3) a una excepción con
significado de negocio, y cada adaptador traduce esa excepción a su idioma. Esta spec deja la
base para que las specs 018–022 extraigan los clientes directo a su lugar final:

- los paquetes vacíos con su frontera de dependencias;
- la jerarquía de excepciones;
- el criterio de "transitoria" que usa la `RetryPolicy`, del lado de los clientes;
- la traducción excepción → code del catálogo, del lado del grafo;
- la red de seguridad que impide agregar una excepción sin su code.

No se mueve ningún cliente: eso es de 018–022.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - El cliente dice qué pasó, sin hablar de HTTP (Priority: P1)

Quien extrae un cliente en las specs 018–022 traduce cada falla del servicio a una excepción de
la jerarquía (`ServiceUnavailable`, `AuthRejected`, `RequestRejected`…), con el servicio, el
status HTTP, el id del job y el detalle como atributos. El código que la recibe (un nodo, una
tool MCP, la app) no necesita conocer el protocolo del servicio.

**Why this priority**: es la pieza que todas las extracciones de la F3 usan; sin ella cada spec
inventaría su propia forma de reportar errores.

**Independent Test**: tests unitarios de la jerarquía: cada clase tiene su marca de transitoria y
los atributos que lee el `context` del `ErrorContract`.

**Acceptance Scenarios**:

1. **Given** un cliente que recibe un `503`, **When** lanza `ServiceUnavailable`, **Then** la
   excepción lleva `service`, `http_status=503` y el detalle del servicio.
2. **Given** cualquier excepción de la jerarquía, **When** se convierte a texto, **Then** el
   mensaje está en español y nombra el servicio.

---

### User Story 2 - La `RetryPolicy` reintenta exactamente lo mismo que hoy (Priority: P1)

El `is_transient` que usan la `RetryPolicy` de los nodos externos y el reintento de los
enriquecedores reconoce las excepciones nuevas por su marca de transitoria, y sigue reconociendo
las de `httpx`, `requests`, `urllib3` y MinIO como hoy.

**Why this priority**: un error de criterio acá se traduce en reintentos de lo que no se arregla
esperando (un `400`, un `500`) o en cortes por lo que sí (un `503`).

**Independent Test**: tests unitarios de `is_transient` con las excepciones nuevas, más los tests
actuales de `is_transient`, que no cambian.

**Acceptance Scenarios**:

1. **Given** un `ServiceUnavailable` o un `ServiceTimeout`, **When** lo evalúa `is_transient`,
   **Then** es transitorio.
2. **Given** `AuthRejected`, `RequestRejected`, `ProtocolMismatch`, `ResourceNotFound`,
   `ServiceFailed` o `JobTimedOut`, **When** lo evalúa `is_transient`, **Then** no es
   transitorio.
3. **Given** las excepciones de librería que hoy son transitorias, **When** las evalúa
   `is_transient`, **Then** el resultado no cambia.

---

### User Story 3 - El nodo traduce la excepción a su code por tipo (Priority: P1)

El clasificador de un nodo recibe una excepción de la jerarquía y devuelve el code del catálogo
según el tipo de la excepción y el servicio que la lanzó, con el mismo `context` que hoy (paths
del estado, status HTTP, id del job, detalle).

**Why this priority**: es lo que permite borrar en 018–022 la lectura de status HTTP de los
clasificadores sin que cambien los codes que ve el operador.

**Independent Test**: tests unitarios de los clasificadores de crosswalk, deduplicación y
`PDFIngest` con excepciones de la jerarquía.

**Acceptance Scenarios**:

1. **Given** el clasificador de un nodo de crosswalk, **When** recibe
   `ServiceUnavailable(service="crosswalk")`, **Then** devuelve `CROSSWALK_SERVICE_UNAVAILABLE`
   con `input_path`, `config_path` y `http_status` en el `context`.
2. **Given** el clasificador de `PDFIngest`, **When** recibe `ServiceTimeout(service="minio")`,
   **Then** devuelve `MINIO_TIMEOUT`; con `ServiceUnavailable(service="minio")` devuelve
   `MINIO_SERVICE_UNAVAILABLE`.
3. **Given** el clasificador de un nodo, **When** recibe una excepción de un servicio que ese nodo
   no usa, **Then** devuelve `None` (la ejecución falla como hoy, o `first_match` prueba el
   siguiente clasificador).
4. **Given** un nodo cuyo `TimeoutPolicy` venció (`NodeTimeoutError`), **When** se clasifica,
   **Then** sigue dando su code `*_JOB_TIMEOUT`, como hoy.

---

### User Story 4 - Una excepción pública sin code no pasa los tests (Priority: P1)

Si alguien agrega una excepción pública en `packages/clients` o `packages/transforms` y no le
asigna un code del catálogo en la tabla de algún servicio, un test unitario falla y dice cuál es.

**Why this priority**: una excepción sin code llega al nodo, el clasificador devuelve `None` y la
ejecución se rompe en el nivel 3. Es el error que más fácil se cuela al extraer clientes.

**Independent Test**: el test recorre los módulos de los dos paquetes y compara contra las tablas
de codes.

**Acceptance Scenarios**:

1. **Given** una clase nueva que hereda de `ServiceError` y no está en ninguna tabla, **When** se
   corren los tests unitarios, **Then** falla un test que nombra la clase.
2. **Given** una tabla que apunta a un code que no está en el catálogo, **When** se corren los
   tests, **Then** falla un test que nombra el code.

---

### User Story 5 - Los paquetes nuevos no dependen del grafo ni de la plataforma (Priority: P2)

`packages/clients` y `packages/transforms` se pueden importar sin cargar LangGraph, LangChain,
`packages.bulk_import`, `packages.platform` ni `apps`.

**Why this priority**: es el criterio de cierre de la F3. Conviene que el test exista desde que
los paquetes están vacíos, así cada extracción lo cumple desde su primer commit.

**Independent Test**: un test importa todos los módulos de los dos paquetes en un proceso aparte
y revisa `sys.modules`.

**Acceptance Scenarios**:

1. **Given** los paquetes nuevos, **When** se importan todos sus módulos en un proceso limpio,
   **Then** no se cargó ningún módulo de `langgraph`, `langchain*`, `packages.bulk_import`,
   `packages.platform` ni `apps`.

---

### Edge Cases

- **Subclase sin entrada propia en una tabla:** el clasificador resuelve por la jerarquía (MRO):
  una subclase de `ServiceUnavailable` usa el code de `ServiceUnavailable` en los servicios que no
  la distinguen. Lo que el test de US4 exige es que cada clase aparezca explícitamente en al menos
  una tabla.
- **`ServiceError` lanzada directamente:** no tiene code en ninguna tabla. El clasificador
  devuelve `None` y la ejecución falla (nivel 3). La base no se lanza; el test la excluye.
- **El mismo tipo con codes distintos según el nodo:** en DSpace, un `ResourceNotFound` puede ser
  la colección (`DSPACE_COLLECTION_NOT_FOUND`) o algo que impide la importación. Por eso la tabla
  de DSpace queda para la 020, que define sus excepciones y sus nodos.
- **`timed_out` de un job:** es un `JobTimedOut` y no es transitorio, igual que hoy: el servicio
  responde y el job no terminó dentro de `poll_timeout`.
- **Status `500`:** `ServiceFailed`, no transitorio (hoy tampoco se reintenta).
- **Clasificador combinado (`first_match`):** una excepción de la jerarquía de un servicio ajeno
  sigue de largo hacia el siguiente clasificador.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: MUST existir `packages/clients` y `packages/transforms` como paquetes importables,
  cada uno con un `README.md` que explica qué entra y su frontera de dependencias.
- **FR-002**: `packages/clients` MUST definir la jerarquía de excepciones con base
  `ServiceError`, que lleva `service`, `http_status`, `job_id` y `detail`, y una marca de clase
  `transient`.
- **FR-003**: `is_transient` MUST vivir en `packages/clients`. MUST reconocer la jerarquía por su
  marca y las excepciones de librería con el mismo criterio que hoy.
  `packages.bulk_import.errors.transient` MUST seguir exportando `is_transient`,
  `TRANSIENT_HTTP_STATUSES` y `MINIO_NETWORK_ERRORS` para que no cambien sus importadores.
- **FR-004**: el grafo MUST tener una tabla por servicio que asigna a cada tipo de excepción un
  code del catálogo, y un clasificador genérico que la consulta por servicio y por jerarquía.
- **FR-005**: los clasificadores de crosswalk, deduplicación y `PDFIngest` MUST reconocer las
  excepciones de la jerarquía de sus servicios y conservar el `context` que arman hoy.
- **FR-006**: MUST existir un test que falle si una excepción pública de `packages/clients` o
  `packages/transforms` no aparece en ninguna tabla, o si una tabla usa un code que no está en el
  catálogo.
- **FR-007**: MUST existir un test que falle si `packages/clients` o `packages/transforms` cargan
  LangGraph, LangChain, `packages.bulk_import`, `packages.platform` o `apps`.
- **FR-008**: el comportamiento del pipeline MUST NOT cambiar: ningún cliente lanza todavía las
  excepciones nuevas.

### Key Entities

- **`ServiceError` y subclases**: excepciones de negocio de los clientes (ver plan, D2).
- **Tabla de codes de un servicio**: `{tipo de excepción: code}` del lado del grafo.
- **`Classification`**: la que ya devuelven los clasificadores (code, mensaje, `context`).

## Success Criteria *(mandatory)*

- **SC-001**: `pytest tests/unit -m "not eval and not llm_eval"` pasa con los 1282 tests de
  antes, más los nuevos, sin xfail nuevos.
- **SC-002**: `python -c "import packages.clients, packages.transforms"` no carga ninguno de los
  módulos prohibidos (FR-007).
- **SC-003**: cada excepción concreta de la jerarquía tiene un code en al menos una tabla, y todos
  los codes de las tablas existen en el catálogo.
- **SC-004**: los tests nuevos están documentados en el sitio de mkdocs y
  `mkdocs build --strict` pasa.

## Fuera de alcance

- Mover clientes, enriquecedores o transformaciones (018–022).
- `ImportOutcomeUnknown` y las excepciones propias de DSpace, con su tabla (020).
- `DataRejected` del deduplicador (`DEDUP_DATA_REJECTED`) (018).
- Borrar de los clasificadores la lectura de status HTTP: cada spec de extracción la borra cuando
  su cliente pasa a lanzar la jerarquía.
- Excepciones de `packages/transforms`: las define la 021.
- Sumar `packages/clients` a la imagen 1: hoy la plataforma no lo usa.
