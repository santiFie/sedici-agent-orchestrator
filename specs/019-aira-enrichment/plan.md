# Implementation Plan: Enriquecimiento con AIRA

**Branch**: `feature/f3-service-packages` | **Date**: 2026-12-31 | **Spec**: [spec.md](./spec.md)

## Summary

Regla de fondo: **solo lo que devuelve `/enrich` a partir de un DOI o un ISBN de la fila se escribe en
los metadatos**. Lo que devuelve `/resolve` es una sugerencia, aunque diga `MATCHED`: va a
`pending_to_review.csv` para que la evalúe el revisor.

1. Fijar el comportamiento actual con una red de regresión que no conoce a los proveedores.
2. Corregir la propagación del título, que hoy se pierde (D14).
3. Agregar el cliente de AIRA en `packages/clients`, sin usarlo.
4. Cambiar `EnrichMetadata` y pasar la misma red sobre el código nuevo.
5. Agregar las sugerencias a la cuarentena, migrar el curador, borrar los enriquecedores y propagar los
   campos nuevos.

## Constitution Check

| Principio | Estado |
|---|---|
| I. Aprobación humana | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ se suma el nodo `SuggestMatches` al subgrafo de enriquecimiento, y la revisión de los dos nodos; `PIPELINE_STEPS` no cambia: no incluye el enriquecimiento |
| III. Contrato de errores | ✅ codes en el catálogo; sin reintentos propios; lo omitido queda en las estadísticas |
| IV. Tests por niveles | ✅ unitarios offline; integración solo si el usuario la pide |
| V. Servicios encapsulados | ✅ cliente en `packages/clients` con excepciones de negocio |
| VI. Trazabilidad | ✅ archivo de resultados por fila en el workspace |
| IX. Configuración por entorno | ✅ `AIRA_*` se lee en el pipeline y llega por parámetro |

## Qué pasa con cada fila

«Completa» quiere decir que tiene título, autor, fecha y tipo, los campos sin los que no se puede
deduplicar. Lo decide `PreDedupSanitizer`, que corre después del enriquecimiento.

| Fila | `/enrich` | `/resolve` | Resultado |
|---|---|---|---|
| Con DOI o ISBN, completa | Sí | No | Se completan sus campos opcionales y sigue |
| Con DOI o ISBN, incompleta, y AIRA trae lo que falta | Sí | No | Pasa a ser deduplicable y sigue |
| Con DOI o ISBN, incompleta, y aún falta algo | Sí | No | Cuarentena, con lo confirmado a la vista |
| Con DOI o ISBN que ningún catálogo tiene, incompleta | Sí | Sí | Cuarentena, con sugerencia |
| Sin identificador, completa | No | No | Sigue sin enriquecer |
| Sin identificador, incompleta | No | Sí | Cuarentena, con sugerencia |

No hace falta distinguir si se completa un campo obligatorio u opcional: depende de la fuente del dato.
Lo confirmado completa cualquier celda vacía; lo sugerido, ninguna.

Medido sobre los CSV de `tests/data` con las reglas del sanitizer (1.776 filas de 6 fuentes):

| Fuente | Filas | Con DOI, incompletas | Sin DOI, completas | Sin DOI, incompletas |
|---|---|---|---|---|
| DOAJ | 1.000 | 0 | 538 | 70 |
| Unpaywall | 246 | 246 (título y autor) | 0 | 0 |
| PubMed | 10 | 3 (tipo) | 0 | 0 |
| Scopus, Springer y OpenAlex | 520 | 0 | 0 | 0 |

- `/resolve` se llama para 70 filas, no para 608.
- A esas 70 les falta la fecha (69) o el autor (1). Sin alguno de los dos, AIRA nunca da `MATCHED`: lo
  útil para el revisor son los **candidatos** de `AMBIGUOUS`.
- El costo de la regla: las 538 completas sin DOI se importan sin DOI, ISSN ni otros datos del catálogo.

## Decisiones

**D1. Dos piezas en `packages/clients/aira.py`.**

- `AiraClient(base_url, *, timeout)`: `enrich(items)` y `resolve(items)`, un request cada uno. Los
  modelos de salida validan los campos que se usan e ignoran los desconocidos.
- `AiraEnricher(client)`: recibe registros y devuelve un resultado por registro. No conoce CSV, columnas
  ni archivos.
  - `enrich(records)` → `ConfirmedMetadata`, por tandas. Para una sola obra: `enrich_by_doi` y
    `enrich_by_isbn`, que usa el curador.
  - `suggest(records)` → `MatchSuggestion`, un tipo distinto y sin `metadata`: no se puede pasar por
    error a la función que completa el CSV.

La conversión de fila a registro y de `metadata` a columnas queda en los nodos.

**D2. Dos nodos, uno por nivel de confianza.** Los dos están en `EnrichmentSubgraph`:

```
START ─(habilitado)→ EnrichMetadata ──→ SuggestMatches ──→ END → MapSediciToGeneric → PreDedupSanitizer
                     /enrich            /resolve
                     completa el CSV    solo escribe enrichment_suggestions.jsonl
```

- `EnrichMetadata` es el único que escribe el CSV genérico, y no llama a `/resolve`.
- `SuggestMatches` no escribe el CSV ni llama a `/enrich`. Si no hay filas para buscar, no llama a AIRA.
- Con nodos separados, si AIRA cae durante las sugerencias se puede seguir sin ellas y conservar lo
  confirmado.

`EnrichMetadata` busca **por DOI**; si no hay, o el DOI da `NOT_FOUND`, **por ISBN**. Se envía un solo
identificador por vez: con los dos, AIRA mezclaría los datos de un capítulo con los del libro. De
`base_fields` se envía solo `title`, que es obligatorio y puede ir vacío.

**D3. Qué recibe el revisor.** `PreDedupSanitizer` agrega a cada fila de `pending_to_review.csv`, junto a
`quarantine_reason`:

| Columna | Contenido |
|---|---|
| `enriquecido_<campo>` | Un campo que completó `/enrich`. Uno por cada columna genérica completada: `enriquecido_author`, `enriquecido_date`… |
| `enriquecido_estado` | `confirmed`, `partial`, `not_found`, `error`, `isbn_mismatch` o `no_identifier` |
| `sugerencia_<campo>` | Un campo que devolvió `/resolve`: `title`, `author`, `date`, `type`, `citation`, `doi` e `isbn`, del `match` o, si no hay, del candidato más parecido |
| `sugerencia_estado` | `matched`, `ambiguous`, `not_found`, `error` o `not_searched` |
| `sugerencia_url` | DOI o ficha de OpenAlex, para abrir y comprobar |
| `sugerencia_evidencia` | «Título 0,97 · coincide un autor · año: sin dato» |
| `sugerencia_alternativas` | Hasta dos candidatos más: título, año y enlace |

`<campo>` es el nombre de la columna genérica. El prefijo dice cuánto confiar en el dato, y una misma
celda nunca aparece con los dos: a una fila confirmada por `/enrich` no se le buscan sugerencias.

- Hoy la cuarentena se arma con el CSV fuente y **pierde lo que se enriqueció**: una fila a la que se le
  completó el autor aparece sin autor, y el motivo dice solo «Sin fecha». `enriquecido_*` lo corrige.
- El candidato se elige por autor coincidente, después por título y después por diferencia de año.
- Solo se agregan las columnas con algún valor en el lote. Si el enriquecimiento está deshabilitado, ninguna.
- Si el revisor acepta una sugerencia con DOI o ISBN, alcanza con copiarlo a la columna de la fuente y
  volver a importar: los datos llegan por `/enrich`. Si solo tiene `openalex_id`, copia los valores.

**Al reimportar, las sugerencias no pueden pasar por datos.** El LLM del crosswalk podría mapear
`sugerencia_doi` a `doi`. `ValidateInputCSVs` descarta las columnas `enriquecido_*`, `sugerencia_*`,
`quarantine_reason` y `dedup_row_id` antes de que las vea.

**D4. A quién se le busca una sugerencia.** A las filas que irían a cuarentena, tienen título y no
quedaron confirmadas por `/enrich`. Se excluyen:

- las de tipo proyecto, informe, memoria, project o report: en la medición de AIRA, 14 de las 20
  `MATCHED` de ese material eran otra ficha. La lista es una constante del nodo;
- el lote entero, si a todas las filas les falta la misma columna: es un problema del crosswalk y el
  sanitizer lo corta con `SANITIZER_SCHEMA_INCOMPLETE`.

La regla de cuarentena no se duplica: se extrae del sanitizer una función pura (correcciones de fecha y
tipo, y motivos) y la usan los dos nodos.

**D5. Codes** (tabla `aira` en `service_codes.py`, contexto con `http_status`, `path` y `detail`):

| Excepción | Code | Categoría | Opciones |
|---|---|---|---|
| `ServiceUnavailable`, `ServiceTimeout`, `NodeTimeoutError` | `ENRICHMENT_SERVICE_UNAVAILABLE` | `transient` | reintentar, seguir, cancelar |
| `ServiceFailed` (500) | `ENRICHMENT_SERVICE_FAILED` | `human_recoverable` | reintentar, seguir, cancelar |
| `RequestRejected` (422), `ProtocolMismatch`, `AuthRejected` | `ENRICHMENT_CONTRACT_ERROR` | `human_recoverable` | seguir, cancelar |
| `ServiceNotConfigured` | `ENRICHMENT_NOT_CONFIGURED` | `human_recoverable` | seguir, cancelar |

En crosswalk y deduplicación, un error de contrato o de configuración es fatal. Acá no: el lote se puede
importar sin enriquecer.

`ResourceNotFound` no está en la tabla porque no puede ocurrir: `http.py` la usa para el 404 de un job, y
AIRA no tiene jobs. Las otras dos situaciones parecidas son:

- **Obra que ningún catálogo tiene:** no es un error. AIRA responde 200 con `NOT_FOUND` en ese ítem, y el
  lote sigue.
- **404 de la ruta** (URL mal puesta o una versión de AIRA sin ese endpoint): es `ProtocolMismatch`. Pausa,
  porque no se consultó ninguna fila.

Tampoco pausa un ítem en `ERROR` dentro de una respuesta 200: se cuenta y, si la fila está incompleta, el
revisor ve que no se pudo consultar.

**D6. Seguir sin AIRA.** Opción `continue_without_aira`, con intención `CONTINUE`, en los dos nodos:

| Nodo | Etiqueta | Sigue en | Efecto |
|---|---|---|---|
| `EnrichMetadata` | Seguir sin enriquecer | END del subgrafo | CSV intacto, sin sugerencias; `enrichment_stats = {total, omitted}` |
| `SuggestMatches` | Seguir sin sugerencias | END del subgrafo | Se conserva lo confirmado; la cuarentena dice `not_searched` |

En `EnrichMetadata` no se aplican las tandas ya obtenidas: el lote queda enriquecido o no, sin puntos
medios. Un grafo de prueba con la misma anidación (raíz → crosswalk → enriquecimiento) confirmó que el
interrupt llega a la raíz, vuelve a pausar al reintentar y continúa en el padre.

**D7. Un archivo de resultados por nodo**, junto al CSV genérico: `enrichment_results.jsonl` y
`enrichment_suggestions.jsonl`.

- Primera línea: hash del CSV de entrada. Después, una línea por fila, identificada por su posición:
  estado, fuentes, título del catálogo y `metadata`; o estado, `match` y todos los candidatos.
- Se agrega al terminar cada tanda. Al volver a correr con el mismo hash se reutilizan las filas
  resueltas y se repiten solo las `ERROR`. Con otro hash, se empieza de nuevo.
- Un archivo ilegible se ignora con un aviso, como `JobRecordStore`.
- El sanitizer los lee para armar D3. También sirven para la auditoría y el issue #62.

**D8. Tandas y tiempos**, según la medición de la guía: 50 ítems en `/enrich`, 25 en `/resolve` y
300 s de espera. Los tamaños son constantes del cliente; el tiempo se puede cambiar con
`AIRA_REQUEST_TIMEOUT`. El nodo late al terminar cada tanda. Una tanda de `/enrich` puede hacer
dos solicitudes (DOI y después ISBN), así que su `idle_timeout` es dos veces el tiempo de espera más 60 s. 300 búsquedas en `/resolve` tardan unos 16 minutos: por eso D7 guarda cada tanda.

**D9. Estadísticas**, con categorías excluyentes:

- `enrichment_stats`: `total = enriched + partial + not_found + isbn_mismatch + skipped + errors`.
  `skipped` son las filas sin identificador. Reemplazan a `enriched_<proveedor>`.
- `suggestion_stats`: `searched = matched + ambiguous + not_found + errors`.

`ApproveImport` muestra las dos con etiquetas en español.

**D10. Curador.** La misma regla vale para `validate_with_enrichers`:

| Estrategia | Endpoint | El agente puede |
|---|---|---|
| `by_doi` | `/enrich` | Corregir campos con la respuesta |
| `by_isbn` (nueva) | `/enrich` | Corregir campos con la respuesta |
| `by_title` | `/resolve` | Solo anotar el candidato en `correction_notes`; el campo va a `fields_to_review` |
| `by_issn` | — | Se quita: identifica la revista |

`by_title` devuelve un estado propio, `unverified`, nunca `found`. Hoy el prompt permite corregir con esa
respuesta si título, autores y año coinciden, así que **más PDF sin DOI ni ISBN van a ir a revisión**.
Por eso el OCR del propio PDF pasa antes que la búsqueda por título, que queda como último recurso.
Cambian las prioridades y los ejemplos 2 y 5. Lo valida la eval del curador, que gasta tokens; uno de sus
5 casos usaba `by_issn`: ahora usa `by_isbn`, y se suma uno que no debe corregir con `unverified`.

**D11. Entorno.** AIRA usa por defecto el puerto 8000, que es el del deduplicador.

- `AIRA_API_URL=http://localhost:8020` y `PIPELINE_AIRA_API_URL` para el contenedor.
- `make up` levanta solo el servicio `citas-extractor`, con `AIRA_API_PORT=8020` y sin cambiar la rama
  de AIRA.
- Se quitan `ENRICHMENT_MAX_CONCURRENCY` y su línea del `.env.pipeline.example`. `OPENALEX_*`,
  `CROSSREF_EMAIL` y `SPRINGER_API_KEY` siguen hasta la 023: los usan los MCP.

**D12. Campos nuevos** (commit aparte):

| AIRA | Genérico | SEDICI |
|---|---|---|
| `language` | `language` | `dc.language[es]` |
| `publisher` | `publisher` | `dc.publisher[es]` |
| `volume`, `issue` | `volume_issue` (`vol. 7, no. 2`) | `sedici.relation.journalVolumeAndIssue[es]` |
| `pages`, o `extent` en libros | `pages` | `dc.format.extent[es]` |
| `abstract`, solo si `language` es `es` | `description` | `dc.description.abstract[es]` |

Un resumen en otro idioma no se propaga: la columna genérica va siempre a `[es]`. El LLM del crosswalk
de la fuente no recibe las columnas nuevas, así su prompt no cambia. El formato y el calificador `[es]` son los
del export de SEDICI.

Si la fuente ya trae el dato con su nombre (`Publisher`, `Journal Volume`), vale el suyo, fila por fila. El motor no
combina dos columnas con el mismo destino, así que el config solo lleva las de la fuente y `MapToSediciFormat`
completa las celdas vacías con el dato del catálogo, en una copia del CSV (`reconciled_with_catalog.csv`).

De `pages` solo se propaga un rango: un número solo suele ser el de artículo (`165` en JHEP), y en
`dc.format.extent` se leería como cantidad de páginas. En el export de SEDICI, los 234 valores son rangos.

**D13. Las materias no se completan.** AIRA devuelve los temas de OpenAlex, en inglés y generales
(«Spanish Literature and Culture Studies»), para casi todas las obras. La columna `subject` va a
`sedici.subject.materias[es]`, así que entrarían como materias en español.

**D14. El título completado por DOI o ISBN no se pierde.** `ValidateInputCSVs` acepta un CSV con DOI y sin
título «permitiendo enriquecer los títulos mediante DOI», pero `MetadataReconciliation` no propaga `title`:
lo comprobé y el título se pierde. Son las 246 filas de Unpaywall. Se corrige en un commit propio, antes de
AIRA, con dos partes:

1. **Propagación.** `MetadataReconciliation` completa las columnas de título que tenga la fuente (la mapeada
   a `title` y la que ya se llame así). Solo crea `title` si no hay ninguna. No se agrega sin más a la lista
   de campos propagados porque el motor de crosswalk no combina dos columnas con el mismo destino: gana la
   última, aunque esté vacía.
2. **Validación en cada run.** Al terminar `MapToSediciFormat`, si el enriquecimiento está habilitado, todas
   las filas del CSV de SEDICI tienen que tener `dc.title`. El sanitizer ya apartó las que no tenían título,
   así que una fila sin él lo perdió en el camino. El run termina con `SEDICI_TITLE_MISSING` (fatal), que
   indica cuántas filas son, cuáles y el config usado. No se genera el SAF ni se importa.

La validación también cubre las causas que no son un bug nuestro, como un config hacia SEDICI provisto por el
usuario que no mapea el título.

**D15. El ISBN identifica el libro, no el capítulo.** Un capítulo o una ponencia con el ISBN del volumen
recibiría los autores del libro, el mismo defecto que el ISSN con la revista. Por eso:

- si el `type` de la fila es un capítulo o una ponencia, no se busca por ISBN: cuenta como fila sin
  identificador;
- si la fila tiene título y el del catálogo es otro, no se aplica nada: `isbn_mismatch`. Se comparan las
  palabras compartidas sobre el total, sin artículos ni preposiciones, con y sin el subtítulo.

Medido el 31/12/2026:

- **SEDICI:** de 90 filas con ISBN, 81 son capítulos, ponencias o resúmenes. AIRA encontró 5, y las 5 eran el
  volumen que contiene a la obra. El `type` no alcanza para detectarlas: los capítulos tienen `dc.type`
  «Libro».
- **Umbral:** con 107 libros de Crossref consultados por ISBN (AIRA los resuelve con OpenLibrary), 0,6
  descarta 4 y no acepta ninguno de los 11.342 pares de libros distintos ni los 5 volúmenes de SEDICI. Con
  0,5 descarta 3 y acepta 2 equivocados.

Con el DOI no se hace esa comparación, porque el catálogo puede tener el título en otro idioma. El archivo
de resultados guarda ambos para medirlo.

## Diferencias de comportamiento

Son las únicas aceptadas. Cada una tiene un test que muestra el resultado nuevo.

| # | Caso | Hoy | Con AIRA |
|---|---|---|---|
| C1 | Fila solo con ISSN | Datos de un artículo cualquiera de la revista | Sin enriquecer |
| C2 | Fila sin DOI ni ISBN | Se completa con el primer resultado de OpenAlex | No se completa. Si está incompleta, lleva sugerencia |
| C3 | Fila con ISBN y título, sin DOI | Título primero | ISBN |
| C4 | Autores hallados por DOI | `Harris, Charles R.` (Crossref) | `Charles R. Harris` |
| C5 | Tipo | `journal-article` (Crossref), `Libro` (OpenLibrary) | `article`, `book` |
| C6 | Servicio caído | Filas en `errors`, el lote sigue | Pausa en la bandeja |
| C7 | DOI vacío | Se completa por título | Queda vacío |
| C8 | Materias vacías | Las completa OpenLibrary, solo con ISBN | No se completan (D13) |
| C9 | Título hallado por DOI | Se pierde en la reconciliación | Llega a SEDICI (D14) |
| C10 | Capítulo con el ISBN del libro | Datos del libro | Sin enriquecer (D15) |
| C11 | `pending_to_review.csv` | Columnas de la fuente y el motivo | Suma las columnas de D3 |

C2 implica más filas en cuarentena que hoy: son las que se completaban con datos sin verificar.
C4 solo afecta a filas sin autores. Es el formato que ya se decidió en AIRA (fase 9), pero puede bajar
la similitud con los autores de SEDICI, que usan coma: conviene mirarlo en el primer run real.

## Tests de regresión

### Nivel 1: red de regresión (`tests/unit/nodes/test_enrichment_regression.py`)

Se escribe **antes** de tocar el nodo y tiene que pasar sobre el código actual. Los casos describen
qué obra conoce el catálogo; un fixture lo traduce al servicio de turno. En el commit 5 cambia el
fixture, no los casos ni las aserciones. Todas las filas que se enriquecen tienen DOI o ISBN: por título
el comportamiento cambia a propósito (C2).

```
caso (CSV de entrada + obras del catálogo) → fixture `catalog` → nodo → CSV de salida
                                              ├ commit 2: dobles de los enriquecedores
                                              └ commit 5: AIRA simulada con httpx.MockTransport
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
| R10 | Cadena `EnrichMetadata` → `PreDedupSanitizer` → `MetadataReconciliation`: el dato llega al CSV reconciliado, también si la columna de la fuente tiene otro nombre, y una fila sin autor que se enriquece ya no va a cuarentena |
| R11 | `pending_to_review.csv` conserva las columnas de la fuente, `dedup_row_id` y `quarantine_reason`, y lo que ya tenía |
| R12 | Un título completado por DOI o ISBN llega a `dc.title[es]` y al `dublin_core.xml` del SAF. Con la fuente sin columna de título, con la columna vacía y con otro nombre. Se suma en el commit 3 |

R10 y R12 cubren lo que más fácil se rompe sin que falle el nodo. Hoy ningún test une esos nodos. Para R12
se usan los nodos reales y un crosswalk simulado con la regla del motor (gana el último mapeo).

La validación de D14 tiene sus propios tests: una fila sin título, ninguna columna `dc.title`, un config del
usuario sin el título y el caso correcto; además, que el grafo compilado corta antes del SAF.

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
- DOI solo, ISBN solo, los dos, y DOI con `NOT_FOUND` que pasa al ISBN. Nunca viajan los dos juntos.
- `NOT_FOUND` y `ERROR` nunca devuelven datos.
- `suggest`: el candidato elegido con y sin `match`, y sin candidatos.

### Nivel 4: nodo y grafo

- `tests/unit/nodes/test_enrichment_nodes.py`: C1–C5, C7, C8 y C10, y las estadísticas que suman `total`.
- **Barrera de confianza** (`tests/unit/nodes/test_suggest_matches.py`):
  - con `/resolve` en `MATCHED` y todos sus datos, el CSV genérico queda byte a byte igual y ningún valor
    sugerido aparece en el CSV reconciliado ni en las copias para el deduplicador;
  - `EnrichMetadata` nunca llama a `/resolve`, y `SuggestMatches` nunca llama a `/enrich`;
  - un caso por fila de la tabla «Qué pasa con cada fila», desde el CSV genérico hasta la salida del
    sanitizer;
  - se buscan exactamente las filas que el sanitizer aparta, salvo las exclusiones de D4.
- **Cuarentena** (`tests/unit/nodes/test_sanitizer_node.py`): las columnas de D3 por estado, la fila
  confirmada a medias, y que repetir el nodo no duplica filas.
- **Reimportación** (`ValidateInputCSVs`): un `pending_to_review.csv` real pierde las columnas reservadas y
  conserva las demás. Un CSV sin ellas no se toca.
- Reanudación, en los dos nodos: falla en la tanda 3; la segunda corrida pide solo lo que falta y el
  resultado es igual al de una corrida sin fallas. Con otro CSV no se reutiliza nada; un archivo truncado
  no rompe.
- `tests/unit/errors/test_enrichment_review.py`, con el subgrafo compilado y `InMemorySaver`:
  - un caso por fila de D5: code, contexto y opciones;
  - reintentar, seguir y cancelar de punta a punta, en cada nodo. Al seguir desde `EnrichMetadata`, el CSV
    es idéntico; desde `SuggestMatches`, conserva lo confirmado;
  - los eventos de recuperación.
- Las guardas existentes cubren el resto: catálogo, tablas, perfiles, permisos de HITL y frontera de
  paquetes.

### Control de la red

Antes del commit 5 se introducen a mano cinco fallas y se comprueba que la red las detecta:
sobrescribir un valor, desplazar una fila, escribir el CSV antes de fallar, aplicar `metadata` de un
`NOT_FOUND` y perder una fila al armar la cuarentena. Los resultados se informan; el código de prueba no
se commitea.

### Tests que se borran

Los de `tests/unit/enrichers/` prueban el código que se elimina. Antes de borrarlos se revisa uno por
uno que su regla esté en AIRA, en la red, o sea una diferencia C1–C11. La tabla va en la descripción
del commit 8.

## Commits

1. `docs(specs): treat /resolve results as suggestions in spec 019`: este ajuste.
2. `test(enrichment): pin current behaviour with a provider-agnostic net`: solo tests.
3. `fix(reconciliation): keep titles completed from the catalog` (D14): propagación, validación y R12.
4. `feat(clients): add AIRA client and enricher`: `aira.py`, tabla, codes, contexto y niveles 2 y 3.
   Nada lo usa.
5. `refactor!: enrich metadata through AIRA`: `EnrichMetadata`, perfil, revisión, resultados por fila,
   entorno y nivel 4. Cambia el fixture de la red.
6. `feat(enrichment): add catalog suggestions to quarantined rows`: `SuggestMatches`, columnas de la
   cuarentena y columnas reservadas al reimportar.
7. `refactor(curator)!: validate records through AIRA`: tool, prompt y tests.
   - Detectado al implementar: la tool `enrich_source_columns_from_doi` del crosswalk de la fuente también
     usaba Crossref. Va en un commit aparte, `refactor(crosswalk)!: infer missing source columns through
     AIRA`. Si AIRA falla, el agente recibe el error y sigue: no pausa. La tool pasa a necesitar AIRA aunque el
     enriquecimiento del lote esté deshabilitado.
8. `refactor!: remove in-house enrichers`.
9. `feat(enrichment): propagate language, publisher, volume, pages and abstract`.
10. `docs: document AIRA enrichment`: READMEs, `importaciones.md`, `mkdocs.yml`, skill `manejo-errores`
    y roadmap.

Los tests unitarios quedan en verde en cada commit. Al final se corre una vez `make test-flow`.

## Riesgos y dependencias

- **AIRA:** la fase 12 ya está commiteada en `refactor/api` (`c05addf`), con `AIRA_API_PORT` y la guía, que
  ahora está en `AIRA/docs/guia-cliente-aira.md`.
- **Cupo de OpenAlex.** `/resolve` gasta una o dos búsquedas por fila: unas 100 al día sin API key y 1.000
  con ella. Con D4, las 1.000 filas de DOAJ gastan entre 70 y 140. `OPENALEX_API_KEY` tiene que estar en el
  `.env` de AIRA.
- **AIRA no tiene autenticación.** Solo debe publicarse en la red interna.
