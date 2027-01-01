---
description: "Tareas de la spec 021: transformaciones locales"
---

# Tasks: Transformaciones locales

**Input**: documentos de diseño en `specs/021-local-transforms/`

**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md),
[data-model.md](data-model.md), [contracts/](contracts/), [quickstart.md](quickstart.md)

**Tests**: obligatorios por el principio IV de la constitución. En cada historia van antes que la
implementación y, si prueban un cambio, tienen que fallar primero.

**Organization**: por historia. Los movimientos de código van primero, en Foundational: son commits sin cambios
de comportamiento. Cada «Commit» se hace solo si el usuario lo pide, con la suite unitaria en verde.

**Límites**: no cambiar nodos, `PIPELINE_STEPS`, el `State` ni el catálogo de codes. No correr
`make test-flow`, integración ni evals sin permiso.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: se puede hacer en paralelo (archivos distintos, sin dependencias pendientes)
- **[Story]**: historia de la spec (US1 a US4)

**«Suite unitaria»** es `pytest tests/unit -m "not eval and not llm_eval"`. Para que tarde menos se puede
repartir en varios procesos de `pytest` a la vez, sin dejar ningún test afuera.

---

## Phase 1: Setup

- [X] T001 Correr la suite unitaria como línea de base (2027-01-01: 1741 passed, 6 deselected)
- [X] T002 Crear `tests/fixtures/saf_reference/` con `input.csv`, un adjunto y `expected/`, el paquete que genera el código **actual** (D8). El CSV cubre varios esquemas e idiomas, valores múltiples, acentos, `&<>"'`, un salto de línea en una celda, celdas vacías y una columna `Unnamed: 0`, y no cae en ningún defecto de la spec. Generar también `real_packages.json` con los tres CSV reales de D8 y agregar en `.gitignore` las excepciones para que se versionen todos los archivos de la fixture (comprobarlo con `git check-ignore`). Generar además `tests/fixtures/metadata_corrections/`, la referencia de los correctores genérico y de SCOPUS
- [X] T003 Crear `tests/unit/transforms/__init__.py` y `tests/unit/transforms/test_saf.py` con la comparación byte a byte contra `tests/fixtures/saf_reference/expected/` y, para los tres CSV reales, contra `real_packages.json`. Por ahora llama a `generate_saf_to_import` y tiene que pasar con el código actual. Comparar también los correctores contra su referencia en `tests/unit/nodes/test_correction_node.py`

**Commit 1**: `docs(specs): add spec 021 (local transforms)` (documentos de la spec).

**Commit 2**: `test(saf): add a reference SAF package` (T002–T003).

---

## Phase 2: Foundational

**Purpose**: dejar el código en su lugar final antes de corregirlo.

- [X] T004 Mover con `git mv` `packages/bulk_import/nodes/source_to_generic/separators.py` a `packages/transforms/separators.py` y `tests/unit/nodes/test_separators.py` a `tests/unit/transforms/test_separators.py`. Cambiar solo imports, también en `packages/bulk_import/nodes/source_to_generic/helpers.py` y `node.py`, y la ruta en `FLUJO.md`
- [X] T005 Correr la suite unitaria y comprobar con `git diff -M` que `separators.py` no cambió

**Commit 3**: `refactor(transforms): move the separator rules to packages/transforms` (T004–T005).

- [X] T006 Mover con `git mv` `packages/bulk_import/scripts/metadata_corrections/` a `packages/transforms/metadata_corrections/`. Cambiar solo los imports y el ejemplo de `__init__.py`, y el import de `packages/bulk_import/nodes/correction_node.py`, que pasa al principio del archivo
- [X] T007 Correr la suite unitaria, incluido `tests/unit/test_package_boundaries.py`

**Commit 4**: `refactor(transforms): move the metadata correctors to packages/transforms` (T006–T007).

- [X] T008 [P] Ampliar `tests/unit/errors/test_service_codes.py`: `TRANSFORM_CODES` entra en las dos guardas; `classify_saf` da `SAF_GENERATION_FAILED` con un `context` válido y devuelve `None` ante cualquier otra excepción. Sumar la tabla a `_emitted_codes` en `tests/unit/errors/test_error_contract.py`
- [X] T009 Crear `packages/transforms/errors.py` con `SafGenerationError`, agregar `TRANSFORM_CODES` en `packages/bulk_import/errors/service_codes.py`, `classify_saf` en `packages/bulk_import/errors/classifiers.py` y el clasificador en el perfil de `GenerateSafToImport` (`packages/bulk_import/errors/profiles.py`) (D7)

**Checkpoint**: T008 en verde. El nodo todavía usa el script viejo y se comporta igual.

---

## Phase 3: User Story 1 - Lo que se importa es lo que decía el CSV (P1) 🎯 MVP

**Goal**: el paquete y el CSV corregido conservan los valores.

**Independent Test**: pasar un CSV con cada defecto por las correcciones y el SAF, y comparar valores.

- [X] T010 [US1] Agregar a `tests/unit/transforms/test_saf.py` los casos de `write_saf`: año con huecos, ceros iniciales, `NA`, carácter de control con su `WARNING`, `dcterms.*`, restos de una generación anterior, adjuntos que chocan por acentos, en subcarpeta, con nombre reservado, repetidos y con acentos en la ruta; `[pt-BR]`, `A || || B`, fila más corta que el encabezado, columnas sin elemento con su `WARNING`, comilla en un encabezado y más de 999 ítems. Sumar `export_10915_all.csv` (500 ítems reales): cada valor del CSV está en el XML de su esquema, con su elemento, calificador e idioma, y no hay valores de más. Traer los casos de `tests/unit/nodes/test_saf_invariants.py` y borrar ese archivo
- [X] T011 [US1] Implementar en `packages/transforms/saf.py` la lectura del CSV (D3). Reglas en `data-model.md`: `CSV listo para SEDICI.Codificación`, `CSV listo para SEDICI.Encabezado de metadato`, `CSV listo para SEDICI.Columnas sin nombre o Unnamed:`, `CSV listo para SEDICI.Columnas sin elemento`, `CSV listo para SEDICI.Celda` y `CSV listo para SEDICI.Filas`
- [X] T012 [US1] Implementar en `packages/transforms/saf.py` los XML por esquema y el filtro de caracteres (D6), según `data-model.md`: `Paquete SAF.dublin_core.xml` y `Paquete SAF.metadata_<esquema>.xml`. La docstring del módulo conserva la atribución a `dspace-csv-archive` (D10)
- [X] T013 [US1] Implementar en `packages/transforms/saf.py` los adjuntos y `contents` (D5), según `data-model.md`: `CSV listo para SEDICI.files`, `Paquete SAF.contents` y `Paquete SAF.<adjuntos>`
- [X] T014 [US1] Implementar `write_saf` en `packages/transforms/saf.py` con el armado en `.tmp` y el reemplazo de D4, según `data-model.md`: `Paquete SAF.item_NNN` y la tabla «Estados del destino»
- [X] T015 [US1] Reducir `packages/bulk_import/nodes/saf_node.py` a un adaptador de `write_saf` que deja escapar sus excepciones. Adaptar `tests/unit/nodes/test_saf_node.py` y `tests/unit/nodes/test_map_to_sedici_format_node.py`, que usaban `_prepare_dataframe`; el caso del CSV inexistente pasa a verificarse en el grafo

**Checkpoint**: T010 en verde. El CSV que entrega `MetadataCorrections` todavía altera números: falta la parte 2.

---

## Phase 4: User Story 2 - Los lotes que hoy salen bien no cambian (P1)

**Goal**: probar que la reescritura no cambió la salida normal.

**Independent Test**: el paquete de referencia es idéntico byte a byte.

- [X] T016 [US2] Apuntar la comparación de `tests/unit/transforms/test_saf.py` a `write_saf`, incluidos los tres CSV reales, sin regenerar `tests/fixtures/saf_reference/`. Si difiere, se corrige `packages/transforms/saf.py`, no la referencia
- [X] T017 [US2] Revisar `packages/bulk_import/scripts/dspace-csv-archive-master/` y borrarla (D10), después de comprobar con `grep` que nada la usa. Actualizar las menciones en `tests/integration/subgraphs/test_export_subgraph.py`, sin correrlo

**Checkpoint**: la referencia pasa sin el script viejo.

---

## Phase 5: User Story 3 - El operador entiende por qué no se pudo generar el paquete (P2)

**Goal**: errores claros, bugs sin disfrazar y lote sin ítems nuevos tratado como final normal.

**Independent Test**: forzar cada falla prevista y una inesperada, y revisar cómo termina el run.

- [X] T018 [US3] Agregar a `tests/unit/transforms/test_saf.py` una fila por falla de la tabla de `contracts/transforms.md`: el mensaje nombra el ítem y el adjunto; un enlace simbólico hacia afuera se rechaza; un destino con contenido ajeno no se borra; una falla a mitad no deja paquete ni temporal; una excepción inesperada escapa
- [X] T019 [US3] Agregar a `tests/unit/nodes/test_saf_node.py`, sobre el grafo de exportación con dobles, que `SafGenerationError` termina en `SAF_GENERATION_FAILED` sin llegar a `ValidateDspaceTarget`, y que un `ValueError` rompe la ejecución
- [X] T020 [US3] Completar en `packages/transforms/saf.py` las fallas previstas de FR-011 hasta que pasen T018 y T019. Solo `OSError` y los errores de lectura del CSV se convierten en `SafGenerationError`
- [X] T021 Correr la suite unitaria y pasar el agente `code-reviewer` con `plan.md` sobre T008–T020

**Commit 5**: `fix(saf): generate the SAF in packages/transforms without altering data` (T008–T021).

---

## Phase 6: User Story 1, parte 2 - Las correcciones conservan los valores (P1)

**Goal**: los años y los identificadores llegan intactos al SAF.

**Independent Test**: correcciones y SAF seguidos, desde el mismo CSV.

- [X] T022 [US1] Ampliar `tests/unit/nodes/test_correction_node.py`: años con huecos, ceros iniciales, `NA` y `nan` sobreviven con el corrector genérico y con el de SCOPUS; `metadata_corrections` seguido de `generate_saf_to_import` conserva los valores, también con `export_10915_all.csv`
- [X] T023 [US1] Leer el CSV como texto en `packages/bulk_import/nodes/correction_node.py` y quitar el reemplazo de `"nan"` en `packages/transforms/metadata_corrections/base.py` y las comparaciones con `"nan"` en `scopus_corrector.py` (D9). La referencia de los correctores no se regenera
- [X] T024 (después de la revisión se sumó `packages/transforms/csv_text.py`, aprobado por el usuario) Correr la suite unitaria y pasar el agente `code-reviewer` con `plan.md` sobre T022–T023

**Commit 6**: `fix(corrections): keep CSV values as text` (T022–T024).

---

## Phase 7: User Story 3, parte 2 - Lote sin ítems nuevos (P2)

**Goal**: un lote donde todo estaba duplicado finaliza con `empty_batch`.

**Independent Test**: un resultado de deduplicación que descarta todo no llega a la exportación.

- [X] T025 [P] [US3] Agregar a `tests/unit/nodes/test_reconciliation_node.py` el lote con todo duplicado (finalización `empty_batch`, `reconciled.csv` escrito sin filas) y comprobar que con ítems nuevos no hay finalización
- [X] T026 [P] [US3] Agregar a `tests/unit/test_pipeline_gates.py` que esa finalización, desde `MetadataReconciliation`, no ejecuta la exportación y deja el run en `completed`
- [X] T027 [US3] Devolver la finalización en `packages/bulk_import/nodes/reconciliation_node.py` (D11)
- [X] T028 Correr la suite unitaria

**Commit 7**: `fix(reconciliation): finish with empty_batch when there is nothing new to import` (T025–T028).

---

## Phase 8: User Story 4 - Las transformaciones se usan sin el grafo (P2)

**Goal**: el paquete queda documentado y su frontera verificada.

**Independent Test**: `tests/unit/test_package_boundaries.py` importa los módulos nuevos en un proceso limpio.

- [X] T029 [US4] Correr `tests/unit/test_package_boundaries.py` y el paso 2 de `specs/021-local-transforms/quickstart.md`, que usa `write_saf` sin el grafo
- [X] T030 [US4] Actualizar `packages/transforms/README.md` y `packages/transforms/__init__.py`: qué hay en cada módulo, cómo agregar un corrector y sin la mención a `DataFrameEnricher`

---

## Phase 9: Polish

- [X] T031 [P] Crear `tests/unit/transforms/README.md`, sumarlo al `nav` de `mkdocs.yml` y actualizar `tests/unit/README.md`, `tests/unit/nodes/README.md`, `tests/unit/errors/README.md` y `tests/fixtures/README.md`
- [X] T032 [P] Actualizar `tests/docs/pipeline_steps_evaluation.md`, `tests/docs/integration/test_export_subgraph.md`, `docs/platform/importaciones.md` (lote sin ítems nuevos) y la sección 3 de `.claude/skills/manejo-errores/SKILL.md` (`TRANSFORM_CODES`)
- [X] T033 Marcar la 021 en `specs/ROADMAP.md`, sumar los correctores a su alcance y correr `mkdocs build --strict`
- [X] T034 Correr la suite unitaria completa y revisar los criterios SC-001 a SC-006 de `specs/021-local-transforms/spec.md`

**Commit 8**: `docs: document the local transforms` (T029–T034).

- [X] T035 Avisar al usuario y, con su permiso, correr `make test-flow` una vez e informar el resultado (2027-01-01: 2 passed)

---

## Dependencies & Execution Order

- **Setup → Foundational → US1 → US2 → US3**: todas tocan `saf.py` o su nodo, así que van en orden.
- **T002 y T003 van antes que todo**: la referencia se genera con el código que después se borra.
- **T017 después de T016**: el script se borra cuando la referencia ya pasa sin él.
- **Fase 6** depende de T006 y T015.
- **Fase 7** no depende del SAF: se puede hacer en cualquier momento después de Setup.
- **US4 y Polish** van al final.

### En paralelo

- T004 y T006 tocan archivos distintos, pero son commits separados: conviene hacerlos uno tras otro.
- T008 se puede escribir mientras se hacen los movimientos.
- T025 y T026; T031 y T032.

## Implementation Strategy

**MVP**: fases 1 a 6. Con eso, lo que se importa coincide con el CSV, y la referencia prueba que el resto no
cambió. US1 sola no alcanza como entrega: sin la fase 6, los años siguen llegando alterados al SAF.

**Después**: fase 7 (lote sin ítems) y documentación.
