# Feature Specification: Pipeline configurable por entorno

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 2 (D9, D10, N8). Cambios mínimos en `core` para que el mismo
pipeline corra en el host (`langgraph dev`) y en el contenedor del worker-pipeline: sin URLs ni
rutas fijas, campos de archivo en los HITL y artefactos en las rutas que fija la plataforma.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - El mismo código en el host y en Docker (Priority: P1)

Un desarrollador corre el pipeline con `langgraph dev` en su máquina; la plataforma lo corre en un
contenedor. Las URLs de los servicios cambian de un entorno a otro sin tocar código.

**Why this priority**: sin esto el worker-pipeline no puede llegar a DSpace, MinIO ni el deduplicador.

**Independent Test**: sin `CROSSWALK_API_URL` (o `MINIO_ENDPOINT`, o las variables de DSpace), el
nodo que la usa falla con un mensaje que nombra la variable.

**Acceptance Scenarios**:

1. **Given** el `.env` del host y las variables `PIPELINE_*` del contenedor, **When** corre el
   pipeline en cada lado, **Then** cada uno usa sus URLs.
2. **Given** una URL obligatoria vacía, **When** un nodo la necesita, **Then** falla con un error que
   nombra la variable.

---

### User Story 2 - Los regex aprobados se comparten (Priority: P2)

Los separadores que un humano aprobó quedan en un archivo compartido por todos los workers.

**Why this priority**: evita volver a preguntar lo mismo en cada run.

**Independent Test**: con `CUSTOM_REGEX_FILE` apuntando a una carpeta nueva, aprobar un regex crea
la carpeta y el archivo.

**Acceptance Scenarios**:

1. **Given** `CUSTOM_REGEX_FILE` definida, **When** se aprueba un regex, **Then** se escribe ahí de
   forma atómica.

---

### User Story 3 - La cuarentena va donde la plataforma la descarga (Priority: P2)

Los registros pendientes de revisión se escriben en la ruta que fija el estado (`artifacts/`), sin
que un nodo pise lo que escribió otro.

**Why this priority**: sin esto la cuarentena no aparece en las descargas.

**Independent Test**: con `pending_to_review_csv_path` en el estado, la curación y el sanitizer
escriben ahí y no borran la ruta.

**Acceptance Scenarios**:

1. **Given** una ruta de pendientes en el estado, **When** la curación no tiene pendientes, **Then**
   no borra esa ruta del estado.

### Edge Cases

- El MCP de DSpace corre en un contenedor de `make up`: usa `DSPACE_MCP_BASE_URL`, distinta de la
  URL del host.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: `core` MUST NOT tener URLs, hosts ni rutas absolutas por defecto; las URLs de
  crosswalk/dedup, DSpace, MinIO, MCPs y el workspace MUST leerse del entorno.
- **FR-002**: Un campo de HITL que pide una ruta de archivo MUST marcarse con `format: file-path`.
- **FR-003**: Los textos de los HITL MUST NOT pedir al operador que edite el `.env`.
- **FR-004**: La curación y el sanitizer MUST respetar `pending_to_review_csv_path` del estado y
  agregar filas sin pisar las existentes.
- **FR-005**: Las reglas de columnas de los CSV de entrada MUST vivir en `packages/csv_rules`,
  compartidas con la api.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: `grep` de `localhost` y rutas absolutas en `core/` no encuentra defaults de URLs.
- **SC-002**: `pytest tests/unit` sigue pasando.

## Assumptions

- FR-003 se cumple: ningún texto de un HITL pide editar el `.env`. El catálogo de errores tiene
  cinco descripciones que lo mencionan (`*_AUTH_REJECTED`), pero son de errores fatales sin
  revisión y no llegan al operador; la spec 015 decidió mantenerlas.
- La spec 015 completó `.env.pipeline.example`: sin variables de la memoria episódica, con las
  variables de ajuste que lee el pipeline y con valor en las URLs del extractor de metadatos.
