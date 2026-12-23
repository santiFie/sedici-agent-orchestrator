# Implementation Plan: Base de los paquetes de servicios

**Branch**: `feature/f3-service-packages` | **Date**: 2026-12-23 | **Spec**: [spec.md](./spec.md)

## Summary

Crear `packages/clients` y `packages/transforms` vacíos salvo por lo que necesitan las
extracciones de 018–022:

1. la jerarquía `ServiceError` en `packages/clients/errors.py`;
2. `is_transient` movido a `packages/clients/transient.py`, con `bulk_import` reexportándolo;
3. del lado del grafo, tablas excepción → code por servicio y un clasificador genérico, ya
   enganchados en los clasificadores de crosswalk, deduplicación y `PDFIngest`;
4. dos tests de guarda: cada excepción pública tiene un code, y los paquetes nuevos no importan el
   grafo ni la plataforma.

Ningún cliente lanza todavía las excepciones nuevas, así que el pipeline no cambia.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: sin dependencias nuevas (`httpx`, `requests`, `urllib3` y `minio` ya
están en `requirements.txt`)

**Storage**: N/A

**Testing**: pytest; tests unitarios nuevos en `tests/unit/clients/`, `tests/unit/errors/` y uno de
frontera

**Target Platform**: imagen `pipeline` (copia `packages/` entero); la imagen 1 no cambia

**Project Type**: monorepo (`apps/` + `packages/`)

**Constraints**: sin cambios de comportamiento (FR-008); los paquetes nuevos no importan LangGraph
ni el resto del monorepo (FR-007)

**Scale/Scope**: unos 4 módulos nuevos, 3 clasificadores tocados y 4 archivos de tests nuevos

## Constitution Check

| Principio | Estado |
|---|---|
| I. Aprobación humana | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ los subgrafos y nodos no cambian |
| III. Contrato de errores | ✅ el catálogo sigue en el grafo; los codes que ve el operador no cambian; `is_transient` conserva el criterio |
| IV. Tests por niveles | ✅ tests unitarios offline, documentados en mkdocs |
| V. Servicios encapsulados | ⚠️ el principio nombra `packages/bulk_import/clients/` como lugar de los clientes; ver D8 |
| VII. Monolito modular | ✅ la imagen 1 no lleva los paquetes nuevos (spec 016, D2) |
| Flujo de desarrollo (ciclo completo de Spec Kit) | ⚠️ ver Complexity Tracking |

## Decisiones

**D1. Ubicación y frontera.** `packages/clients/` (I/O con servicios) y `packages/transforms/`
(lógica local). Pueden importar la stdlib, librerías de terceros y `packages.csv_rules`. No pueden
importar `langgraph`, `langchain*`, `packages.bulk_import`, `packages.platform` ni `apps`. La
dirección permitida es la inversa: el grafo, el MCP y la app importan los paquetes.

**D2. Jerarquía de excepciones** (`packages/clients/errors.py`):

| Clase | Hereda de | `transient` | Cuándo la lanza un cliente |
|---|---|---|---|
| `ServiceError` | `Exception` | `False` | Base; no se lanza directo |
| `ServiceUnavailable` | `ServiceError` | `True` | Sin conexión, error de red o status `408`, `429`, `502`, `503`, `504` (o su equivalente en S3: `ServiceUnavailable`, `SlowDown`) |
| `ServiceTimeout` | `ServiceUnavailable` | `True` | Timeout de conexión o de lectura de un request |
| `JobTimedOut` | `ServiceError` | `False` | El servicio responde, pero el job no terminó dentro de `poll_timeout` |
| `AuthRejected` | `ServiceError` | `False` | `401`, `403`, credenciales rechazadas o sin configurar |
| `RequestRejected` | `ServiceError` | `False` | Otro `4XX` sobre el pedido |
| `ResourceNotFound` | `ServiceError` | `False` | No existe lo que se pidió (colección, bucket, objeto) |
| `ProtocolMismatch` | `ServiceError` | `False` | La API no es la que espera el cliente: ruta fija con `404`, `405`, `2XX` sin un campo necesario |
| `ServiceFailed` | `ServiceError` | `False` | El servicio respondió y falló: `500`, job `FAILED` o `CANCELLED` |

- Los nombres siguen los del roadmap (sin sufijo `Error`).
- `transient` es un atributo de clase (`ClassVar[bool]`), así la `RetryPolicy` decide por tipo y
  el clasificador por tipo, sin flags que puedan contradecirse.
- `ServiceTimeout` hereda de `ServiceUnavailable`: hoy un timeout de red es transitorio en todos
  los servicios y solo MinIO lo distingue (`MINIO_TIMEOUT`). Los demás lo resuelven por herencia a
  `*_SERVICE_UNAVAILABLE`.
- Atributos: `service: str` (constante del cliente: `"crosswalk"`, `"deduplicator"`, `"minio"`,
  `"metadata_extractor"`, …), `http_status: int | None`, `job_id: int | None`,
  `detail: str | None`. El mensaje está en español y nombra el servicio.
- **Qué no entra:** `ImportOutcomeUnknown` (020, con la idempotencia de DSpace) y `DataRejected`
  del deduplicador (018). Se agregan con su cliente, y el test de D6 obliga a darles un code.

**D3. `is_transient` pasa a `packages/clients/transient.py`.** Se mueven `is_transient`,
`TRANSIENT_HTTP_STATUSES` y `MINIO_NETWORK_ERRORS`, y se suma una rama primera:
`isinstance(exc, ServiceError) → exc.transient`. Las ramas de `httpx`, `requests`, `urllib3` y
MinIO se quedan: los clientes las necesitan para reintentar antes de traducir (p. ej. el
`retry_transient` de los enriquecedores).

`packages/bulk_import/errors/transient.py` queda como adaptador:

- reexporta `TRANSIENT_HTTP_STATUSES` y `MINIO_NETWORK_ERRORS`;
- `is_transient(exc)` = el de `packages.clients` **o** la rama de `JwtRestClientError`, que no se
  puede mover porque esa clase sigue en `bulk_import` hasta la 018;
- `is_pdf_transient` no cambia (se mueve en la 022).

Así no cambia ningún importador (`profiles.py`, `classifiers.py`, `base_enricher.py`,
`metadata_extractor_client.py` y los tests).

**D4. Tablas de codes por servicio** (`packages/bulk_import/errors/service_codes.py`):

```python
SERVICE_CODES: Mapping[str, Mapping[type[ServiceError], str]] = {
    "crosswalk": {
        ServiceUnavailable: "CROSSWALK_SERVICE_UNAVAILABLE",
        JobTimedOut: "CROSSWALK_JOB_TIMEOUT",
        AuthRejected: "CROSSWALK_AUTH_REJECTED",
        RequestRejected: "CROSSWALK_REQUEST_INVALID",
        ProtocolMismatch: "CROSSWALK_PROTOCOL_ERROR",
        ServiceFailed: "CROSSWALK_JOB_FAILED",
    },
    "deduplicator": {...},          # mismos tipos con los codes DEDUP_*
    "minio": {
        ServiceUnavailable: "MINIO_SERVICE_UNAVAILABLE",
        ServiceTimeout: "MINIO_TIMEOUT",
        AuthRejected: "MINIO_AUTH_REJECTED",
        ResourceNotFound: "MINIO_BUCKET_NOT_FOUND",
    },
    "metadata_extractor": {
        AuthRejected: "PDF_EXTRACTOR_AUTH_REJECTED",
    },
}
```

- Las tablas se envuelven en `MappingProxyType`, igual que el catálogo.
- Solo entran los servicios cuyos codes ya existen y no dependen del nodo. DSpace queda para la
  020: el mismo tipo da codes distintos según el nodo (`DRY_RUN_FAILED`, `IMPORT_FAILED`,
  `DSPACE_COLLECTION_NOT_FOUND`).
- Las fallas de un PDF puntual (`classify_pdf_item`) no son codes del catálogo y no entran: son
  etiquetas de la cuarentena y se ven en la 022.

**D5. Clasificador genérico.** Se parte en dos funciones:

- `service_code(exc, services) -> Optional[str]`, en `service_codes.py`:
  - devuelve `None` si `exc` no es un `ServiceError` o si `exc.service` no está en `services`;
  - si no, busca el code recorriendo `type(exc).__mro__` en la tabla del servicio. Sin code →
    `None`.
- `classify_service_error(exc, services, context) -> Optional[Classification]`, en
  `classifiers.py`, que arma la `Classification`.
  - Va en `classifiers.py` porque `Classification` vive ahí: en `service_codes.py`, los dos
    módulos se importarían mutuamente.
  - El mensaje es `str(exc)`.
  - El `context` es el que ya arma el clasificador del nodo:
    - en crosswalk y deduplicación incluye `_service_attrs(exc)`;
    - en `PDFIngest`, no: `MinioContext` no tiene `http_status` ni `job_id`.
  - `service` no entra al `context`: los modelos de contexto rechazan campos extra.

Se engancha como primera rama, después del chequeo de `NodeTimeoutError`, en:

- `crosswalk_classifier` (`services=("crosswalk",)`);
- `classify_deduplicate` (`services=("deduplicator",)`);
- `classify_pdf_ingest` (`services=("minio", "metadata_extractor")`).

Hoy esa rama nunca se activa, porque ningún cliente lanza la jerarquía. Cada spec de extracción
borra después las ramas viejas de su servicio.

**D6. Test de cobertura del catálogo** (`tests/unit/errors/test_service_codes.py`):

- recorre con `pkgutil.walk_packages` todos los módulos de `packages.clients` y
  `packages.transforms`, y junta las clases públicas (sin `_`) que heredan de `Exception` y están
  definidas en ese módulo;
- excluye solo la base `ServiceError`;
- falla, nombrando la clase, si alguna no aparece **explícitamente** como clave en al menos una
  tabla de `SERVICE_CODES`;
- falla, nombrando el code, si alguna tabla usa un code que no está en el catálogo.

Más tests de comportamiento: resolución por MRO (`ServiceTimeout` en crosswalk da
`CROSSWALK_SERVICE_UNAVAILABLE`), servicio ajeno → `None`, y los tres clasificadores con la
jerarquía, incluido el `context`.

**D7. Test de frontera** (`tests/unit/test_package_boundaries.py`). Igual que
`test_image_boundary`: en un proceso aparte importa todos los módulos de los dos paquetes y
verifica que `sys.modules` no tenga `langgraph*`, `langchain*`, `packages.bulk_import*`,
`packages.platform*` ni `apps*`.

**D8. Enmienda de la constitución a 2.1.0 (MINOR) y skill `manejo-errores`.** El principio V
nombra a `packages/bulk_import/clients/` como el lugar de los clientes. La enmienda:

- suma `packages/clients` al principio V;
- agrega la regla de frontera de D1;
- agrega la regla de arquitectura: los clientes de `packages/clients` reportan sus fallas con
  excepciones de negocio, cada adaptador las traduce y el catálogo es del grafo.

Es MINOR porque agrega reglas. Va en su propio commit `docs: amend constitution to v2.1.0`.

El mecanismo (tablas de `service_codes.py`, pasos para integrar un error nuevo) no entra a la
constitución: cambia con cada spec de la F3 y obligaría a enmendarla cada vez. Va a una skill del
proyecto, `.claude/skills/manejo-errores/SKILL.md`, que explica el modelo de errores y las listas
de pasos, y que el agente `code-reviewer` carga cuando un cambio toca el manejo de errores. Las
specs que cambien el mecanismo actualizan la skill en el mismo commit.

**D9. Docker y empaquetado sin cambios.** La imagen `pipeline` copia `packages/` entero y el
worker-pipeline monta `./packages`. La imagen 1 copia solo `platform` y `csv_rules` (016, D2).
`pyproject.toml` ya incluye `packages*`.

## Cambios por archivo

### Código nuevo

- `packages/clients/__init__.py`: docstring del paquete; exporta la jerarquía e `is_transient`.
- `packages/clients/errors.py`: jerarquía de D2.
- `packages/clients/transient.py`: `is_transient`, `TRANSIENT_HTTP_STATUSES` y
  `MINIO_NETWORK_ERRORS` (D3).
- `packages/clients/README.md`: qué entra, la frontera, cómo elegir la excepción y el paso
  obligatorio de agregar la tabla en el grafo.
- `packages/transforms/__init__.py` y `packages/transforms/README.md`: solo el esqueleto y la
  frontera.
- `packages/bulk_import/errors/service_codes.py`: tablas de D4 y `service_code` (D5).

### Código existente

- `packages/bulk_import/errors/transient.py`: adaptador de D3.
- `packages/bulk_import/errors/classifiers.py`: `classify_service_error` y la rama nueva en los tres
  clasificadores de D5.

### Tests

- `tests/unit/clients/test_service_errors.py`: atributos y mensaje de la jerarquía; marca
  `transient` por clase; `is_transient` con la jerarquía y con un caso por familia de librería.
- `tests/unit/errors/test_service_codes.py`: D6.
- `tests/unit/test_package_boundaries.py`: D7.
- Los tests actuales de `is_transient` y de los clasificadores no cambian.

### Documentación

- `tests/unit/clients/README.md`, `tests/unit/errors/README.md` y `tests/unit/README.md`: los
  tests nuevos.
- `.specify/memory/constitution.md`: D8.
- `.claude/skills/manejo-errores/SKILL.md` y `.claude/agents/code-reviewer.md`: D8.
- `specs/ROADMAP.md`: la fila 017 enlaza la spec y se marca ✅ al cerrar.

## Orden de trabajo y commits

1. `docs(specs): add spec 017 (service packages base)`: `spec.md` y `plan.md`.
2. `feat(clients): add service error hierarchy and is_transient`:
   - `packages/clients`, `packages/transforms` y `errors/transient.py`;
   - `test_service_errors.py` y `test_package_boundaries.py`.
3. `feat(errors): classify service errors by type`:
   - `service_codes.py` y los clasificadores;
   - `test_service_codes.py`.
4. `docs: amend constitution to v2.1.0`.
5. `docs: add error handling skill`: la skill `manejo-errores` y su referencia en `code-reviewer`.
6. `docs: document service packages tests`: READMEs de tests y roadmap.

Cada commit deja los tests unitarios en verde. Antes de commitear, el código pasa por el agente
`code-reviewer` con este plan. No hace falta un run real: ningún camino de ejecución cambia
(FR-008). Alcanza con los tests unitarios y `mkdocs build --strict`.

## Riesgos

- **R1. Divergencia de `is_transient`** durante 018–022, mientras convivan la versión de
  `packages.clients` y el adaptador. Mitigación: los tests actuales de `is_transient` siguen
  importando la versión de `bulk_import`, y los nuevos prueban la de `packages.clients`. La rama de
  `JwtRestClientError` se borra en la 018.
- **R2. Codes que dependen del nodo.** Un servicio cuyo mismo tipo necesita codes distintos según
  el nodo (DSpace) no entra en una tabla por servicio. Mitigación: queda para la 020, que puede
  sumar una tabla por nodo que pise la del servicio sin cambiar `classify_service_error`.
- **R3. Tablas que nadie usa hasta la 018.** Las ramas nuevas de los clasificadores no se activan
  en producción hasta que los clientes lancen la jerarquía. Mitigación: los tests de D6 las
  ejercitan con excepciones construidas en el test.

## Complexity Tracking

| Desvío | Por qué | Alternativa descartada |
|---|---|---|
| Sin `/speckit-clarify`, `/speckit-tasks` ni `/speckit-analyze` | La spec es acotada y las decisiones abiertas se resuelven al revisar este plan. Los commits de arriba hacen de lista de tareas | Ciclo completo: más artefactos que cambios |
