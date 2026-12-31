# Feature Specification: Enriquecimiento con AIRA

**Feature Branch**: `feature/f3-service-packages`
**Created**: 2026-12-31
**Status**: Propuesta
**Input**: Roadmap, F3, spec 019. Los enriquecedores propios se reemplazan por AIRA. El cliente y la
orquestación van en `packages/clients`. Contrato: `AIRA/roadmap/guia-cliente-aira.md`.

## Contexto

`EnrichMetadata` consulta hoy cuatro catálogos con clientes propios
(`packages/bulk_import/clients/enrichers/`) y completa los campos vacíos del CSV genérico. AIRA
consulta los mismos catálogos y suma dos cosas que acá no existen: distingue «no encontrado» de «no
se pudo consultar» y verifica que una obra hallada por título sea la buscada.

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

**Independent Test**: la red de regresión del plan (R1–R10) pasa antes y después del cambio, con los
mismos casos y las mismas aserciones.

**Acceptance Scenarios**:

1. **Given** una fila con DOI y sin autores, **When** AIRA responde `ENRICHED`, **Then** se completan
   sus campos vacíos y los demás quedan igual.
2. **Given** una fila sin DOI ni ISBN, **When** `/resolve` da `MATCHED`, **Then** se enriquece con el
   identificador del `match`.
3. **Given** una fila `AMBIGUOUS` o `NOT_FOUND`, **When** termina el nodo, **Then** queda sin cambios
   y se cuenta en las estadísticas.
4. **Given** un ítem en `PARTIAL`, **When** termina el nodo, **Then** se aplican sus datos y se cuenta
   aparte.
5. **Given** un ítem en `ERROR`, **When** termina el nodo, **Then** el lote sigue, la fila queda sin
   cambios y se cuenta en `errors`.

### User Story 2 - Si AIRA falla, decide el operador (Priority: P1)

El enriquecimiento es opcional: una caída de AIRA no puede cortar el lote ni saltearse en silencio.
El run se pausa en la bandeja y el operador elige reintentar, seguir sin enriquecer o cancelar.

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

1. **Given** una fila que solo tiene ISSN, **When** corre el nodo, **Then** no se enriquece.
2. **Given** dos filas sin identificador que reciben el mismo `match`, **When** corre el nodo,
   **Then** ninguna se enriquece y se cuentan como `ambiguous`.
3. **Given** una fila de tipo proyecto o informe sin identificador, **When** corre el nodo, **Then**
   no se busca por título.

### User Story 4 - Las decisiones se pueden revisar después (Priority: P2)

Cada run deja un archivo con el estado de cada fila, el `match` completo y los candidatos. Permite
auditar las coincidencias y medir los casos dudosos (issue #62).

### User Story 5 - El curador consulta AIRA (Priority: P2)

`validate_with_enrichers` conserva sus estados `found`, `not_found`, `service_error` e
`invalid_request`, y suma `ambiguous`. Desaparece la estrategia `by_issn`.

### User Story 6 - Más campos llegan a SEDICI (Priority: P3)

Idioma, editorial, volumen y número, páginas y resumen se propagan hasta el CSV de SEDICI. Va en un
commit propio, después de la integración.

### Edge Cases

- **Filas sin autores o sin año:** nunca dan `MATCHED`, así que no se envían a `/resolve` (cada
  búsqueda consume cupo de OpenAlex). Se cuentan en `skipped`.
- **DOI o ISBN con `NOT_FOUND`:** se prueba la obra en `/resolve`, como hoy la cadena sigue con el
  título. El DOI de la fuente no se reemplaza.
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
- **FR-004**: `EnrichMetadata` MUST tener clasificador, `TimeoutPolicy` y revisión humana con la
  opción de seguir sin enriquecer.
- **FR-005**: un reintento MUST NOT repetir las tandas que AIRA ya respondió para el mismo CSV.
- **FR-006**: `enrichment_stats` MUST tener categorías excluyentes que sumen `total`.
- **FR-007**: `packages/bulk_import/clients/enrichers/` y sus tests MUST eliminarse.
- **FR-008**: los tests MUST detectar un cambio de contrato de AIRA (plan, nivel 2).

## Success Criteria *(mandatory)*

- **SC-001**: los tests unitarios pasan (hoy, 1412), sin xfail nuevos.
- **SC-002**: la red de regresión pasa sobre el código viejo y sobre el nuevo, sin editar los casos ni
  las aserciones entre ambos.
- **SC-003**: `grep -rn "EnricherFactory\|clients.enrichers" packages apps tests` no encuentra nada.
- **SC-004**: `make test-flow` pasa, y también un run real con enriquecimiento contra AIRA.
- **SC-005**: `mkdocs build --strict` pasa.

## Fuera de alcance

- El agente para los casos dudosos (issue #62).
- Cambios en AIRA.
- Eliminar los MCP de Crossref, OpenAlex y Springer (023) y mover `DataFrameEnricher` a
  `packages/transforms` (021).
- Descartar un DOI cuyo título en el catálogo no coincide con el de la fila. Hoy tampoco se controla;
  el archivo de resultados guarda ambos títulos para medirlo.
