# Feature Specification: Enriquecimiento con AIRA

**Feature Branch**: `feature/f3-service-packages`
**Created**: 2026-12-31
**Status**: Implementada. Un caso de la eval del curador es inestable (búsqueda por título): lo resuelve la 053
**Input**: Roadmap, F3, spec 019. Los enriquecedores propios se reemplazan por AIRA. El cliente y la
orquestación van en `packages/clients`. Contrato: `AIRA/docs/guia-cliente-aira.md`.

## Contexto

`EnrichMetadata` consulta hoy cuatro catálogos con clientes propios
(`packages/bulk_import/clients/enrichers/`) y completa los campos vacíos del CSV genérico. AIRA
consulta los mismos catálogos y distingue «no encontrado» de «no se pudo consultar».

**Regla de confianza:** solo se escribe en los metadatos lo que `/enrich` devuelve a partir de un DOI o un
ISBN de la fila. `/resolve` busca por título y puede devolver otra obra, aunque diga `MATCHED`: su
resultado es una sugerencia para el revisor de `pending_to_review.csv`.

El código actual tiene tres defectos que esta migración corrige:

- **Búsqueda por título sin verificar:** toma el primer resultado de OpenAlex, sea o no la obra.
- **Búsqueda por ISSN:** toma un artículo cualquiera de la revista. El ISSN identifica la revista,
  no la obra.
- **Limpieza del DOI con `lstrip("https://doi.org/")`:** borra caracteres sueltos, no el prefijo.

Los dos primeros pueden escribir metadatos de otra obra en SEDICI.

`validate_with_enrichers`, la tool del agente curador, usa los mismos enriquecedores y también migra.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - El lote se enriquece con AIRA sin perder datos (Priority: P1)

Una importación con enriquecimiento completa los campos vacíos del CSV genérico con los datos de
AIRA. Los valores de la fuente, el orden y la cantidad de filas no cambian.

**Independent Test**: la red de regresión del plan (R1–R11) pasa antes y después del cambio, con los
mismos casos y las mismas aserciones.

**Acceptance Scenarios**:

1. **Given** una fila con DOI y sin autores, **When** AIRA responde `ENRICHED`, **Then** se completan
   sus campos vacíos y los demás quedan igual.
2. **Given** una fila con ISBN y sin DOI, **When** AIRA responde `ENRICHED`, **Then** se completa igual que
   con un DOI.
3. **Given** una fila con DOI a la que le falta un campo obligatorio, **When** AIRA lo trae, **Then** la
   fila se puede deduplicar y no va a cuarentena.
4. **Given** un ítem en `PARTIAL`, **When** termina el nodo, **Then** se aplican sus datos y se cuenta
   aparte.
5. **Given** un ítem en `ERROR`, **When** termina el nodo, **Then** el lote sigue, la fila queda sin
   cambios y se cuenta en `errors`.

### User Story 2 - Si AIRA falla, decide el operador (Priority: P1)

El enriquecimiento es opcional: una caída de AIRA no puede cortar el lote ni saltearse en silencio.
El run se pausa en la bandeja y el operador elige reintentar, seguir sin enriquecer o cancelar. Si cae al
buscar sugerencias, seguir conserva lo ya confirmado.

**Independent Test**: tests sobre el grafo compilado con checkpointer, uno por opción.

**Acceptance Scenarios**:

1. **Given** AIRA caída, **When** se agotan los reintentos, **Then** hay una solicitud en la bandeja
   con las tres opciones.
2. **Given** esa solicitud, **When** el operador sigue sin enriquecer, **Then** corre
   `MapSediciToGeneric`, el CSV no cambió y las estadísticas dicen que se omitió.
3. **Given** AIRA caída en la tanda 9 de 12, **When** el operador reintenta, **Then** no se repiten
   las 8 tandas ya respondidas.
4. **Given** un `422` o `AIRA_API_URL` vacía, **When** falla el nodo, **Then** se puede seguir sin
   enriquecer o cancelar. No se ofrece reintentar: daría el mismo error.

### User Story 3 - No entran metadatos de otra obra (Priority: P1)

**Acceptance Scenarios**:

1. **Given** una fila sin DOI ni ISBN, **When** `/resolve` da `MATCHED`, **Then** ningún dato del `match`
   llega al CSV genérico, al deduplicador ni a SEDICI.
2. **Given** una fila que solo tiene ISSN, **When** corre el nodo, **Then** no se enriquece.
3. **Given** un capítulo con el ISBN del libro, **When** corre el nodo, **Then** no recibe los datos del
   libro.

### User Story 4 - El revisor recibe sugerencias (Priority: P1)

Una fila sin identificador y sin algún campo obligatorio no puede seguir. Llega a
`pending_to_review.csv` con lo que AIRA encontró por título, para que el revisor (hoy una persona, más
adelante quizás un agente) decida si es la misma obra y tome los datos del mismo archivo.

**Acceptance Scenarios**:

1. **Given** una fila sin fecha ni identificador, **When** `/resolve` devuelve candidatos, **Then** la fila
   de la cuarentena muestra el más parecido, su enlace y en qué coincide.
2. **Given** una fila completa sin identificador, **When** corre el lote, **Then** sigue sin enriquecer y
   no se busca por título.
3. **Given** una fila con DOI a la que `/enrich` le completó el autor pero no la fecha, **When** va a
   cuarentena, **Then** el revisor ve el autor confirmado.
4. **Given** un `pending_to_review.csv` que se vuelve a importar, **When** se valida la entrada, **Then**
   las columnas de sugerencias se descartan. Un DOI copiado a la columna de la fuente se enriquece por
   `/enrich`.
5. **Given** una fila de tipo proyecto o informe, **When** corre el nodo, **Then** no se busca por título.

### User Story 5 - Las decisiones se pueden revisar después (Priority: P2)

Cada run deja un archivo con el estado de cada fila, el `match` completo y los candidatos. Permite
auditar las coincidencias y medir los casos dudosos (issue #62).

### User Story 6 - El curador consulta AIRA (Priority: P2)

`validate_with_enrichers` consulta por DOI y por ISBN (`by_isbn`, nueva) y conserva sus estados `found`,
`not_found`, `service_error` e `invalid_request`. `by_title` devuelve `unverified`: el agente no corrige
con esa respuesta. Desaparece `by_issn`.

### User Story 7 - El título completado por DOI llega a SEDICI (Priority: P1)

Hoy se pierde en la reconciliación, sin aviso. Se corrige antes de integrar AIRA.

**Acceptance Scenarios**:

1. **Given** un CSV con DOI y sin columna de título, **When** el enriquecimiento lo completa, **Then** el
   título está en `dc.title` del SAF.
2. **Given** una fila con la columna de título vacía, con cualquier nombre, **When** se completa, **Then**
   llega igual, y los títulos de las demás filas no cambian.
3. **Given** una fila que llega al CSV de SEDICI sin título, **When** termina el mapeo, **Then** el run se
   corta con un error que dice cuáles son, y no se importa nada.

### User Story 8 - Más campos llegan a SEDICI (Priority: P3)

Idioma, editorial, volumen y número, páginas y resumen se propagan hasta el CSV de SEDICI. Va en un
commit propio, después de la integración.

### Edge Cases

- **Filas sin autores o sin año:** nunca dan `MATCHED`, pero sí candidatos. Son casi todas las que
  necesitan sugerencia.
- **Fila incompleta sin título:** no se puede buscar. Va a cuarentena con `not_searched`.
- **DOI con `NOT_FOUND`:** se prueba el ISBN, si hay. Si tampoco está y la fila está incompleta, se busca
  una sugerencia. El DOI de la fuente no se reemplaza.
- **Fila incompleta con `ERROR` en `/enrich`:** va a cuarentena con el aviso de que no se pudo consultar.
- **`metadata` en `NOT_FOUND` y `ERROR`:** repite lo enviado. No se aplica.
- **Marcadores de vacío (`nan`, `None`):** no son identificadores.
- **Respuesta 200 sin un campo necesario, con ítems de menos o con otro `item_id`:**
  `ProtocolMismatch`.
- **Un campo nuevo en la respuesta de AIRA:** se ignora.
- **Lote sin filas para consultar:** no se llama a AIRA.

## Requirements *(mandatory)*

- **FR-001**: `packages/clients/aira.py` MUST contener el cliente y la orquestación, y cumplir la
  frontera del paquete. La URL y los límites llegan por parámetro.
- **FR-002**: las fallas del protocolo MUST traducirse con `packages/clients/http.py` a la jerarquía
  existente.
- **FR-003**: `EnrichMetadata` MUST completar solo celdas vacías y escribir el CSV una sola vez, al
  final. Si falla, el CSV MUST quedar byte a byte como estaba.
- **FR-004**: `EnrichMetadata` y `SuggestMatches` MUST tener clasificador, `TimeoutPolicy` y revisión
  humana con la opción de seguir sin AIRA.
- **FR-005**: un reintento MUST NOT repetir las tandas que AIRA ya respondió para el mismo CSV.
- **FR-006**: `enrichment_stats` MUST tener categorías excluyentes que sumen `total`.
- **FR-007**: `packages/bulk_import/clients/enrichers/` y sus tests MUST eliminarse.
- **FR-008**: los tests MUST detectar un cambio de contrato de AIRA (plan, nivel 2).
- **FR-009**: un dato de `/resolve` MUST NOT llegar al CSV genérico, a las copias del deduplicador ni al CSV
  reconciliado, cualquiera sea su estado.
- **FR-010**: `pending_to_review.csv` MUST incluir los campos completados por `/enrich` como
  `enriquecido_<campo>` y los devueltos por `/resolve` como `sugerencia_<campo>`, y `ValidateInputCSVs` MUST descartarlas si el archivo se vuelve a importar.
- **FR-011**: un título completado por DOI o ISBN MUST llegar al CSV de SEDICI y al SAF.
- **FR-012**: con el enriquecimiento habilitado, el run MUST cortarse antes de generar el SAF si alguna fila
  del CSV de SEDICI quedó sin título.

## Success Criteria *(mandatory)*

- **SC-001**: los tests unitarios pasan (hoy, 1412), sin xfail nuevos.
- **SC-002**: la red de regresión pasa sobre el código viejo y sobre el nuevo, sin editar los casos ni
  las aserciones entre ambos.
- **SC-003**: `grep -rn "EnricherFactory\|clients.enrichers" packages apps tests` no encuentra nada.
- **SC-004**: `make test-flow` pasa, y también un run real con enriquecimiento contra AIRA.
- **SC-005**: `mkdocs build --strict` pasa.

## Fuera de alcance

- Resolver la cuarentena desde la plataforma y relanzar esas filas (issue #29), y el agente revisor
  (issue #62). Se propone una spec propia.
- Cambios en AIRA.
- Eliminar los MCP de Crossref, OpenAlex y Springer (023) y mover `DataFrameEnricher` a
  `packages/transforms` (021).
- Descartar un DOI cuyo título en el catálogo no coincide con el de la fila. Hoy tampoco se controla;
  el archivo de resultados guarda ambos títulos para medirlo.
