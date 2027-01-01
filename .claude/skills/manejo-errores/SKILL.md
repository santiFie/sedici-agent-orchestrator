---
name: manejo-errores
description: Cómo funciona el manejo de errores del pipeline (ErrorContract, catálogo de codes, clasificadores, RetryPolicy, escalamiento, ErrorReview) y cómo integrar un error nuevo. Usala antes de agregar o cambiar un code del catálogo, una excepción de packages/clients o packages/transforms, un clasificador, la RetryPolicy o el TimeoutPolicy de un nodo, o un nodo que llame a un servicio externo; también al revisar un cambio que toque packages/bulk_import/errors/.
---

# Manejo de errores del pipeline

Esta skill es un mapa: explica el modelo y los pasos, y apunta al código y a los tests. Los
detalles viven en los docstrings de `packages/bulk_import/errors/` y en
`tests/unit/errors/README.md`. Las reglas que no se negocian están en la constitución
(principios III y V): esta skill no las reemplaza.

Si un cambio de una spec modifica lo que se describe acá (archivos, tablas, pasos), actualizá esta
skill en el mismo commit.

## 1. Modelo

### El contrato

- **`ErrorContract`** (`errors/contract.py`): un hecho inmutable. Dice qué nodo falló, con qué
  `code`, de qué categoría y con qué evidencia (`context`). Los nodos no lo construyen a mano:
  usan `build_error(code, node, message, **context)` (`errors/report.py`).
- **Categoría** (`ErrorCategory`): sale siempre del catálogo, nunca la elige el nodo. Las
  categorías son niveles de escalamiento, que solo pueden subir (`escalate`):

  | Nivel | Categoría | Quién lo atiende |
  |---|---|---|
  | 0 | `transient` | La `RetryPolicy` del nodo |
  | 1 | `agent_recoverable` | Un agente de recuperación (N1), con presupuesto de intentos |
  | 2 | `human_recoverable` | `ErrorReview[<nodo>]`: el operador elige una opción |
  | 3 | `fatal` / `unresolved` | Nadie: corta la fase con una finalización |

- **Catálogo** (`errors/catalog.py`, `ERROR_CODES`): un único archivo central. Cada code declara:
  - su categoría;
  - una descripción;
  - el `context_model`, de `errors/context.py`: pydantic con `extra="forbid"`; `detail` se sanea
    y se trunca;
  - opcionalmente, un `ReviewSpec`: título, severidad, opciones → intención y presentador.
- **Finalizaciones** (`PipelineTermination`): decisiones, no errores (`OPERATOR_ABORTED`,
  `IMPORT_REJECTED`, `EMPTY_BATCH`). No van al catálogo.
- **Fallas de un ítem que no detienen el lote**, como la cuarentena de PDFs
  (`classify_pdf_item`): son etiquetas propias, no codes del catálogo.

### Dos caminos de entrada

1. **El nodo reporta un error de dominio** (camino 1): detecta la condición, devuelve
   `report(build_error(...))` y termina normalmente. La arista de salida
   (`add_error_edges` → `make_error_router`) decide el destino.
2. **El nodo lanza una excepción** (camino 2). Pasa por estos pasos:
   - la `RetryPolicy` del nodo reintenta mientras `is_transient(exc)` sea True;
   - después, el `error_handler` (`errors/handler.py`) le pide al clasificador del perfil del
     nodo una `Classification` (code, mensaje, `context`);
   - si el clasificador devuelve `None`, la excepción se relanza y la ejecución falla (nivel 3).
     Es a propósito: lo no previsto no se oculta;
   - un `transient` que llega al handler ya agotó sus reintentos y sube a `human_recoverable`.

En los dos caminos, `report` escribe:
- un error terminal en `termination`;
- uno abierto en `node_errors[nodo]`, donde el gate de la fase lo cierra como `unresolved` si
  nadie lo atiende.

Además registra un `RecoveryEvent`, que alimenta las métricas (`errors/metrics.py`).

### Escalamiento y revisión

`escalation_target` (`errors/escalation.py`) elige el destino de un error abierto:

- el agente de N1, si hay presupuesto;
- `ErrorReview[<nodo>]`, si el nodo tiene revisión y el code define un `ReviewSpec`;
- END del subgrafo, en cualquier otro caso.

`ErrorReview` (`errors/review.py`) arma las opciones del `ReviewSpec`:

- `retry`, `retry_later` y `abort` vienen dadas;
- las demás se pasan con `add_error_review(..., options=...)`.

Cada opción devuelve una intención (`RETRY`, `RESUME_AT(p)`, `CONTINUE`, `TERMINATE`,
`errors/intent.py`), que el perfil del nodo traduce a un nodo concreto (`resolve_intent`).

### Perfiles de nodo

`errors/profiles.py` declara para cada nodo:
- la fase;
- el `NodeKind`, que define su `RetryPolicy`: solo `EXTERNAL` reintenta solo, y `PIVOT` (efecto
  no idempotente, como `ImportToDspace`) nunca;
- el clasificador, el agente, la revisión y los puntos de reanudación;
- el `TimeoutPolicy`: solo en nodos async, y su clasificador tiene que reconocer
  `NodeTimeoutError`.

`errors/wiring.py` aplica todo eso al grafo con:
- `add_node`;
- `add_error_edges`;
- `add_error_review`.

### Clientes y transitoriedad (F3)

- **Las excepciones de negocio de los clientes** están en `packages/clients/errors.py`: la base
  `ServiceError` (`service`, `http_status`, `job_id`, `detail`) y las subclases
  `ServiceUnavailable`, `ServiceTimeout`, `JobTimedOut`, `AuthRejected`, `ServiceNotConfigured`,
  `RequestRejected`, `DataRejected`, `ResourceNotFound`, `ProtocolMismatch` y `ServiceFailed`.
  Cada clase declara `transient`.
- **Respuestas HTTP y errores de red:** `packages/clients/http.py` los traduce
  (`error_for_response`, `network_errors`). Un cliente nuevo sobre `httpx` los usa en lugar de
  interpretar los status por su cuenta.
- **Datos del rechazo:** si el servicio señala un dato de entrada (archivo, fila, campo), el
  cliente lo interpreta y lanza `DataRejected` con esos atributos. El clasificador solo los copia
  al `context`, nunca parsea el mensaje del servicio.
- **`is_transient`** está en `packages/clients/transient.py`. El grafo lo usa a través de
  `packages/bulk_import/errors/transient.py`, que lo reexporta sin cambios.
  - Transitorio: lo que se arregla esperando (red, 408, 429, 502, 503, 504).
  - No transitorio: un 500 o un `NodeTimeoutError`.
- **De excepción a code** (`errors/service_codes.py`): una tabla por servicio y una búsqueda por
  jerarquía (`service_code`). `classify_service_error` (`errors/classifiers.py`) arma la
  `Classification`. Ante un `ServiceError`, el clasificador del nodo devuelve directo ese
  resultado (`None` si es de otro servicio), sin seguir con sus reglas de librería.
- **DSpace tiene una tabla por nodo** (spec 020), porque la misma excepción da codes distintos:
  `DSPACE_TARGET_CODES` (`ValidateDspaceTarget`) y `DSPACE_DRY_RUN_CODES` (`DryRunImport`). El
  perfil se la pasa a `dspace_classifier`. `ImportToDspace` no tiene tabla: `SafImporter`
  (`packages/clients/dspace_import.py`) nunca deja escapar un `ServiceError`; devuelve un
  `ImportResult` y el nodo lo traduce a `IMPORT_FAILED` o `IMPORT_OUTCOME_UNKNOWN`.
- Mientras dure la F3 conviven dos estilos. Los clientes ya extraídos (crosswalk y deduplicador,
  spec 018; AIRA, spec 019; DSpace, spec 020) lanzan la jerarquía. Los que siguen en
  `packages/bulk_import/clients/` todavía lanzan
  sus excepciones viejas.

## 2. Agregar un code nuevo al catálogo

1. Elegí la categoría por lo que hace falta para resolverlo, no por el tipo de excepción:
   - credenciales rechazadas y fallas del LLM son `fatal`;
   - un servicio caído es `transient`, y su revisión ofrece `retry_later`;
   - un job que el servidor no pudo completar es `human_recoverable` con `retry_later`.
2. Usá un `context_model` que ya exista en `errors/context.py`, o creá uno.
   - Solo los campos que el operador o las métricas necesitan.
   - Los artefactos van por ruta, nunca su contenido.
3. Si se revisa, definí el `ReviewSpec`:
   - toda revisión MUST tener una opción con intención `TERMINATE` (por lo general `abort`);
   - un code `transient` MUST ofrecer `retry_later`;
   - un code `fatal` no lleva revisión;
   - si una opción reanuda, el punto tiene que existir en los `resume_points` del perfil del
     nodo;
   - si el nodo es opcional, conviene una opción para seguir sin él. Modelo: `EnrichMetadata` y
     `SuggestMatches`, con `continue_without_aira`.
4. Emitilo desde un nodo (camino 1) o desde un clasificador (camino 2).
   - `test_every_catalog_code_is_emitted` busca `build_error("X"`, `Classification("X"`, etc.
   - Un code que aparece en una tabla de `service_codes.py` cuenta como emitido: el clasificador
     del nodo lo devuelve a través de `classify_service_error` (spec 018).
5. Si la revisión necesita un presentador nuevo, registralo con `add_error_review(...,
   presenters=...)`.

## 3. Agregar una excepción a `packages/clients` o `packages/transforms`

1. Definila en el `errors.py` del paquete, heredando de la clase cuyo significado amplía. Por
   ejemplo, `DataRejected(RequestRejected)`. Sumala a `__all__`.
   - No le agregues flags que la clasificación tenga que leer: si cambia el code, es otra clase.
   - `transient` se hereda; redefinilo solo si cambia.
2. Agregala como clave en la tabla de cada servicio que la lanza, en `errors/service_codes.py`. Si
   la lanza DSpace, en las dos tablas de sus nodos. Si es de `packages/transforms`, en
   `TRANSFORM_CODES`: no hay servicio, y el clasificador del nodo (`classify_saf`) la reconoce por su
   clase.
   - Si el code no existe, seguí la sección 2.
   - Si un servicio no la distingue, puede resolverse por la clase base: no hace falta repetirla
     en todas las tablas.
3. Verificá que el `context` que arma el clasificador del nodo sea válido para el
   `context_model` del code. Por ejemplo, `MinioContext` no acepta `http_status`.
   `test_classifier_gives_the_table_code_with_a_valid_context` lo prueba para cada entrada.
4. El cliente traduce el protocolo a la excepción: el status HTTP, el código de S3 o el flag del
   job se interpretan una sola vez, en el cliente, y nunca más en el clasificador.

## 4. Nodo nuevo que llama a un servicio

1. Lógica en `packages/bulk_import/nodes/`, y el I/O en un cliente de `packages/clients`.
2. Perfil en `errors/profiles.py`:
   - `NodeKind.EXTERNAL`, si repetirlo es seguro;
   - `NodeKind.PIVOT`, si no;
   - el clasificador: `first_match(...)` si usa más de un servicio o lee artefactos
     (`classify_artifact` primero);
   - `review=True`, si algún code suyo se revisa;
   - `timeout`, si corresponde.
3. En el subgrafo, cablealo con `add_node`, `add_error_edges` y, si tiene revisión,
   `add_error_review`.
4. Si consulta el servicio por tandas:
   - late al terminar cada una (`node_heartbeat`, `utils/heartbeat.py`) y su `TimeoutPolicy` usa
     `idle_timeout`, no `run_timeout`;
   - guarda cada tanda en un `RowResultStore` (`utils/row_results.py`), así un reintento no repite
     las ya respondidas.
5. Si es un nodo nuevo del pipeline: `PIPELINE_STEPS` y `_NODE_FUNCTIONS` en
   `packages/bulk_import/graph.py`.

## 5. Prohibiciones

- `except Exception` que oculte la causa. Lo inesperado escapa y rompe la ejecución.
- Reintentos o timeouts propios en el nodo, en lugar de `RetryPolicy` y `TimeoutPolicy`.
- Reintentar automáticamente una operación no idempotente ante un resultado desconocido.
- Elegir la categoría en el nodo: sale del catálogo.
- Leer `str(exc)` o el status HTTP en un clasificador para un servicio cuyo cliente ya lanza la
  jerarquía.
- Que `packages/clients` o `packages/transforms` importen el grafo, LangGraph o la plataforma.

## 6. Tests que vigilan esto

| Test | Qué rompe |
|---|---|
| `tests/unit/errors/test_error_contract.py` | Code emitido fuera del catálogo o code del catálogo sin emisor; revisión sin opción `TERMINATE`; `transient` sin `retry_later`; `fatal` con revisión |
| `tests/unit/errors/test_service_codes.py` | Excepción pública sin code en ninguna tabla; code de una tabla fuera del catálogo; `context` del clasificador inválido para el code |
| `tests/unit/clients/test_service_errors.py` | Marca `transient` de cada clase; criterio de `is_transient` |
| `tests/unit/test_package_boundaries.py` | `packages/clients` o `packages/transforms` cargan módulos prohibidos |
| `tests/unit/errors/test_wiring.py` | `RetryPolicy` o `error_handler` de un nodo distintos de su perfil; `ImportToDspace` que se reintenta |
| `tests/unit/errors/test_enrichment_review.py` | Con AIRA caída: opciones de cada code, reintentar desde la tanda que falló, seguir sin AIRA y cancelar, en el grafo compilado |
| `tests/unit/errors/test_escalation.py` y `test_escalation_graph.py` | Clasificación y destinos del escalamiento, en funciones y en el grafo compilado |

Todos son unitarios y offline: `pytest tests/unit/errors tests/unit/clients
tests/unit/test_package_boundaries.py`.
