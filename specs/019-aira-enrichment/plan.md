# Implementation Plan: Enriquecimiento con AIRA

**Branch**: `feature/f3-service-packages` | **Date**: 2026-12-31 | **Spec**: [spec.md](./spec.md)

## Summary

1. Fijar el comportamiento actual con una red de regresión que no conoce a los proveedores.
2. Agregar el cliente de AIRA en `packages/clients`, sin usarlo.
3. Cambiar `EnrichMetadata` y pasar la misma red sobre el código nuevo.
4. Migrar el curador, borrar los enriquecedores y propagar los campos nuevos.

## Constitution Check

| Principio | Estado |
|---|---|
| I. Aprobación humana | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ se suma `ErrorReview[EnrichMetadata]`; `PIPELINE_STEPS` no cambia |
| III. Contrato de errores | ✅ codes en el catálogo; sin reintentos propios; lo omitido queda en las estadísticas |
| IV. Tests por niveles | ✅ unitarios offline; integración solo si el usuario la pide |
| V. Servicios encapsulados | ✅ cliente en `packages/clients` con excepciones de negocio |
| VI. Trazabilidad | ✅ archivo de resultados por fila en el workspace |
| IX. Configuración por entorno | ✅ `AIRA_*` se lee en el pipeline y llega por parámetro |

## Decisiones

**D1. Dos piezas en `packages/clients/aira.py`.**

- `AiraClient(base_url, *, timeout)`: `resolve(items)` y `enrich(items)`, un request cada uno. Los
  modelos de salida validan los campos que se usan e ignoran los desconocidos.
- `AiraEnricher(client)`: recibe registros y devuelve un resultado por registro. No
  conoce CSV, columnas ni archivos.

La conversión de fila a registro y de `metadata` a columnas queda en el nodo.

**D2. Flujo.** Las tandas van de a una: AIRA ya paraleliza adentro y los catálogos tienen cupo.

1. Con DOI o ISBN → `/enrich`. Si da `NOT_FOUND`, pasa al paso 2.
2. Con título, autores y año, y un tipo admitido (D4) → `/resolve`. El resto → `skipped`.
3. `MATCHED` sin repetir (D3) → `/enrich` con su DOI, su ISBN o su `openalex_id`, en ese orden.

De `base_fields` se envía solo `title`, que es obligatorio. AIRA completa `metadata` con lo enviado:
con menos datos propios, lo que vuelve es del catálogo.

**D3. `match` repetido.** Si dos filas sin identificador reciben la misma obra, o una recibe el DOI
que otra fila ya trae, no se enriquecen las que llegaron por título: `ambiguous`. No se puede saber
si son la misma obra repetida o dos parecidas.

**D4. Tipos sin búsqueda por título.** Las filas cuyo `type` contiene proyecto, informe, memoria,
project o report no se envían a `/resolve`. En la medición de AIRA, 14 de las 20 `MATCHED` de ese
material eran otra ficha. La lista es una constante del nodo.

**D5. Codes** (tabla `aira` en `service_codes.py`, contexto con `http_status`, `path` y `detail`):

| Excepción | Code | Categoría | Opciones |
|---|---|---|---|
| `ServiceUnavailable`, `ServiceTimeout`, `NodeTimeoutError` | `ENRICHMENT_SERVICE_UNAVAILABLE` | `transient` | reintentar, seguir, cancelar |
| `ServiceFailed` (500) | `ENRICHMENT_SERVICE_FAILED` | `human_recoverable` | reintentar, seguir, cancelar |
| `RequestRejected` (422), `ProtocolMismatch`, `ResourceNotFound`, `AuthRejected` | `ENRICHMENT_CONTRACT_ERROR` | `human_recoverable` | seguir, cancelar |
| `ServiceNotConfigured` | `ENRICHMENT_NOT_CONFIGURED` | `human_recoverable` | seguir, cancelar |

En crosswalk y deduplicación los dos últimos casos son fatales. Acá no: el lote se puede importar sin
enriquecer.

**D6. Opción `skip_enrichment`.** Intención `CONTINUE`, con `continue_to=END` del subgrafo; el padre
sigue con `MapSediciToGeneric`. Borra el error y deja `enrichment_stats = {total, omitted}`. No aplica
las tandas ya obtenidas: el lote queda enriquecido o no, sin puntos medios.

Un grafo de prueba con la misma anidación (raíz → crosswalk → enriquecimiento) confirmó que el
interrupt llega a la raíz, vuelve a pausar al reintentar y continúa en el padre.

**D7. Resultados por fila en `enrichment_results.jsonl`**, junto al CSV genérico.

- Primera línea: hash del CSV de entrada. Después, una línea por fila: estado, `match`, candidatos,
  título del catálogo, fuentes y `metadata`.
- Se agrega al terminar cada tanda. Al volver a correr con el mismo hash se reutilizan las filas
  resueltas y se repiten solo las `ERROR`. Con otro hash, se empieza de nuevo.
- Un archivo ilegible se ignora con un aviso, como `JobRecordStore`.
- Sirve también para la auditoría y el issue #62. No se suma a los descargables de la plataforma.

**D8. Tandas y tiempos**, según la medición de la guía: 50 ítems en `/enrich`, 25 en `/resolve` y
300 s de espera. Los tamaños son constantes del cliente; el tiempo se puede cambiar con
`AIRA_REQUEST_TIMEOUT`. El nodo late al terminar cada tanda y su `idle_timeout` es el tiempo de espera
más 60 s. Un lote de 300 filas sin identificador tarda unos 16 minutos: por eso D7 guarda cada tanda.

**D9. Estadísticas.** `total = enriched + partial + not_found + ambiguous + skipped + errors`.
Reemplazan a `enriched_<proveedor>`. `ApproveImport` las muestra con etiquetas en español.

**D10. Curador.** `by_doi` usa `/enrich`. `by_title` usa `/resolve` y suma los parámetros `author` y
`year`; sin ellos no puede haber `MATCHED`. `AMBIGUOUS` devuelve `ambiguous` y el agente deja el campo
para revisión. Se quita `by_issn`. Cambia el prompt, así que lo valida la eval del curador, que gasta
tokens.

**D11. Entorno.** AIRA usa por defecto el puerto 8000, que es el del deduplicador.

- `AIRA_API_URL=http://localhost:8020` y `PIPELINE_AIRA_API_URL` para el contenedor.
- `make up` levanta solo el servicio `citas-extractor`, con `AIRA_API_PORT=8020` y sin cambiar la rama
  de AIRA.
- Se quitan `ENRICHMENT_MAX_CONCURRENCY` y su línea del `.env.pipeline.example`. `OPENALEX_*`,
  `CROSSREF_EMAIL` y `SPRINGER_API_KEY` siguen hasta la 023: los usan los MCP.

**D12. Campos nuevos** (commit aparte):

| AIRA | Genérico | SEDICI |
|---|---|---|
| `language` | `language` | `dc.language` |
| `publisher` | `publisher` | `dc.publisher` |
| `volume`, `issue` | `volume_issue` | `sedici.relation.journalVolumeAndIssue` |
| `pages`, o `extent` en libros | `pages` | `dc.format.extent` |
| `abstract`, solo si `language` es `es` | `description` | `dc.description.abstract[es]` |

Un resumen en otro idioma no se propaga: la columna genérica va siempre a `[es]`. El LLM del crosswalk
de la fuente no recibe las columnas nuevas, así su prompt no cambia.

**D13. Las materias no se completan.** AIRA devuelve los temas de OpenAlex, en inglés y generales
(«Spanish Literature and Culture Studies»), para casi todas las obras. La columna `subject` va a
`sedici.subject.materias[es]`, así que entrarían como materias en español.

## Diferencias de comportamiento

Son las únicas aceptadas. Cada una tiene un test que muestra el resultado nuevo.

| # | Caso | Hoy | Con AIRA |
|---|---|---|---|
| C1 | Fila solo con ISSN | Datos de un artículo cualquiera de la revista | Sin enriquecer |
| C2 | Título sin DOI | Primer resultado de OpenAlex | Solo `MATCHED` |
| C3 | Fila con ISBN y título, sin DOI | Título primero | ISBN primero |
| C4 | Autores hallados por DOI | `Harris, Charles R.` (Crossref) | `Charles R. Harris` |
| C5 | Tipo | `journal-article` (Crossref), `Libro` (OpenLibrary) | `article`, `book` |
| C6 | Servicio caído | Filas en `errors`, el lote sigue | Pausa en la bandeja |
| C7 | DOI completado por título | `https://doi.org/10…` | `10…` |
| C8 | Materias vacías | Las completa OpenLibrary, solo con ISBN | No se completan (D13) |

C4 solo afecta a filas sin autores. Es el formato que ya se decidió en AIRA (fase 9), pero puede bajar
la similitud con los autores de SEDICI, que usan coma: conviene mirarlo en el primer run real.

## Tests de regresión

### Nivel 1: red de regresión (`tests/unit/nodes/test_enrichment_regression.py`)

Se escribe **antes** de tocar el nodo y tiene que pasar sobre el código actual. Los casos describen
qué obra conoce el catálogo; un fixture lo traduce al servicio de turno. En el commit 4 cambia el
fixture, no los casos ni las aserciones.

```
caso (CSV de entrada + obras del catálogo) → fixture `catalog` → nodo → CSV de salida
                                              ├ commit 2: dobles de los enriquecedores
                                              └ commit 4: AIRA simulada con httpx.MockTransport
```

| # | Invariante |
|---|---|
| R1 | Una celda con valor nunca cambia, aunque el catálogo tenga otro |
| R2 | Se completan `author`, `date`, `citation`, `issn` y `type` si están vacíos |
| R3 | Se conservan la cantidad, el orden y los `id` de las filas, incluidos los repetidos y con ceros a la izquierda |
| R4 | Cada fila recibe los datos de su obra, aunque las respuestas lleguen en otro orden |
| R5 | Varios autores se unen con ` \|\| ` |
| R6 | `nan`, `None` y espacios cuentan como vacío, en la fila y en la respuesta |
| R7 | Una obra inexistente deja la fila igual |
| R8 | Una excepción no prevista escapa, cierra el cliente y deja el CSV byte a byte igual |
| R9 | Falta el CSV → `GENERIC_CSV_MISSING`; enriquecimiento deshabilitado → ninguna llamada |
| R10 | Cadena `EnrichMetadata` → `PreDedupSanitizer` → `MetadataReconciliation`: el dato llega al CSV reconciliado, también si la columna de la fuente tiene otro nombre, y una fila sin autor que se enriquece sale de la cuarentena |

R10 cubre lo que más fácil se rompe sin que falle el nodo. Hoy ningún test une los tres nodos.

### Nivel 2: contrato con AIRA

- `tests/unit/clients/test_aira_client.py`:
  - la forma exacta de cada request. AIRA rechaza los campos desconocidos, así que uno de más es un
    422 para toda la tanda;
  - las respuestas reales de la guía, guardadas en `tests/fixtures/aira/`, una por estado;
  - la traducción de errores: 422, 500, 503, timeout, sin conexión, JSON inválido, ítems de menos e
    `item_id` ajeno.
- `tests/integration/clients/test_aira_contract.py` (solo si lo pedís): compara los modelos con el
  `/openapi.json` real y hace un `/enrich` y un `/resolve`.

### Nivel 3: orquestación (`tests/unit/clients/test_aira_enricher.py`)

- División en tandas: 0, 1, el máximo y uno más, para cada endpoint, y nunca una fila sin identificador en `/enrich`.
- Un caso por rama de D2, más el identificador elegido (DOI, ISBN, `openalex_id`).
- D3: dos filas con el mismo `match`, y un `match` que ya es el DOI de otra fila.
- `NOT_FOUND` y `ERROR` nunca devuelven datos.

### Nivel 4: nodo y grafo

- `tests/unit/nodes/test_enrichment_nodes.py`: C1–C5, C7 y C8, D4, y las estadísticas que suman `total`.
- Reanudación: falla en la tanda 3; la segunda corrida pide solo lo que falta y el CSV final es igual
  al de una corrida sin fallas. Con otro CSV no se reutiliza nada; un archivo truncado no rompe.
- `tests/unit/errors/test_enrichment_review.py`, con el subgrafo compilado y `InMemorySaver`:
  - un caso por fila de D5: code, contexto y opciones;
  - reintentar, seguir y cancelar de punta a punta. Al seguir, corre `MapSediciToGeneric` y el CSV es
    idéntico;
  - los eventos de recuperación.
- Las guardas existentes cubren el resto: catálogo, tablas, perfiles, permisos de HITL y frontera de
  paquetes.

### Control de la red

Antes del commit 4 se introducen a mano cuatro fallas y se comprueba que la red las detecta:
sobrescribir un valor, desplazar una fila, escribir el CSV antes de fallar y aplicar `metadata` de un
`NOT_FOUND`. Los resultados se informan; el código de prueba no se commitea.

### Tests que se borran

Los de `tests/unit/enrichers/` prueban el código que se elimina. Antes de borrarlos se revisa uno por
uno que su regla esté en AIRA, en la red, o sea una diferencia C1–C7. La tabla va en la descripción
del commit 6.

## Commits

1. `docs(specs): add spec 019 (AIRA enrichment)`.
2. `test(enrichment): pin current behaviour with a provider-agnostic net`: solo tests.
3. `feat(clients): add AIRA client and enricher`: `aira.py`, tabla, codes, contexto y niveles 2 y 3.
   Nada lo usa.
4. `refactor!: enrich metadata through AIRA`: nodo, perfil, revisión, resultados por fila, entorno y
   nivel 4. Cambia el fixture de la red.
5. `refactor(curator)!: validate records through AIRA`: tool, prompt y tests.
6. `refactor!: remove in-house enrichers`.
7. `feat(enrichment): propagate language, publisher, volume, pages and abstract`.
8. `docs: document AIRA enrichment`: READMEs, `importaciones.md`, `mkdocs.yml`, skill `manejo-errores`
   y roadmap.

Los tests unitarios quedan en verde en cada commit. Al final se corre una vez `make test-flow`.

## Riesgos y dependencias

- **AIRA tiene cambios sin commitear** (fase 12: puertos, límite de Crossref y la guía). `AIRA_API_PORT`
  (D11) es uno de ellos: tienen que estar commiteados antes del commit 4.
- **Cupo de OpenAlex.** `/resolve` gasta una o dos búsquedas por fila: unas 100 al día sin API key y 1.000
  con ella. `OPENALEX_API_KEY` tiene que estar en el `.env` de AIRA. Si el cupo se agota, esas filas quedan en `errors`.
- **AIRA no tiene autenticación.** Solo debe publicarse en la red interna.
