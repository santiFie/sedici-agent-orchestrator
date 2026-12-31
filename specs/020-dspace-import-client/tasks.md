---
description: "Tareas de la spec 020: importación y validación en DSpace"
---

# Tasks: Importación y validación en DSpace

**Input**: documentos de diseño en `specs/020-dspace-import-client/`

**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md),
[data-model.md](data-model.md), [contracts/](contracts/), [quickstart.md](quickstart.md)

**Tests**: obligatorios por el principio IV de la constitución. En cada historia van antes que la
implementación y tienen que fallar primero.

**Organization**: por historia. US1 tiene dos fases (3 y 6): «Retomar» necesita que el nodo ya use el
cliente nuevo. Cada «Commit» se hace solo si el usuario lo pide, con los tests unitarios en verde.

**Límites**: no tocar `enrichment_nodes.py`, `saf_node.py` ni el formato del SAF. En los archivos
compartidos con la 019 y la 021, cambiar solo lo de DSpace. No correr `make test-flow`, integración ni
nada que escriba en DSpace sin permiso.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: se puede hacer en paralelo (archivos distintos, sin dependencias pendientes)
- **[Story]**: historia de la spec (US1 a US4)

**«Suite unitaria»** es `pytest tests/unit -m "not eval and not llm_eval"`. Para que tarde menos se puede
repartir en varios procesos de `pytest` a la vez, sin dejar ningún test afuera.

---

## Phase 1: Setup

- [X] T001 Correr la suite unitaria como línea de base (2026-12-31: 1412 passed, 2 xfailed)
- [X] T002 Guardar los nombres y parámetros actuales de las tools del MCP en `specs/020-dspace-import-client/contracts/mcp-tools-baseline.json` (41 tools)

---

## Phase 2: Foundational

**Purpose**: el cliente HTTP, que usan todas las historias.

- [X] T003 [P] Ampliar `tests/unit/clients/test_http_errors.py` con los errores de red de `requests` (timeout, conexión, respuesta cortada, error de configuración que se propaga) y el `404` de recurso (D2)
- [X] T004 [P] Crear `tests/unit/clients/test_dspace_client.py`: login, CSRF, datos faltantes, renovación ante `401`, una fila por status de la tabla de `contracts/dspace-client.md`, respuesta ilegible y métodos de procesos. Incluir los casos de `tests/unit/clients/test_dspace_client_timeout.py`, que se borra en T032
- [X] T005 Ampliar `packages/clients/http.py` con la traducción de `requests` y el `404` de recurso, sin cambiar lo que reciben crosswalk y deduplicador
- [X] T006 Crear `packages/clients/dspace.py` con `DSpaceClient` según `contracts/dspace-client.md`, a partir de `mcps/dspace_mcp/src/dspace_client.py` (que sigue en uso hasta T032)

**Checkpoint**: T003 y T004 en verde; `tests/unit/test_package_boundaries.py` pasa.

---

## Phase 3: User Story 1 - Un lote nunca se importa dos veces (P1) 🎯 MVP, parte 1: cliente

**Goal**: el registro de envío impide el reenvío y guarda el id del proceso.

**Independent Test**: con un DSpace simulado, cortar la importación en cada punto, repetirla y contar
los envíos.

- [X] T007 [US1] Crear `tests/unit/clients/test_dspace_import.py` con un DSpace simulado que cuenta envíos: registro previo al envío; corte antes de enviar, al enviar y durante la espera; rechazo que permite repetir; otro lote y otra colección; registro que no se puede crear; ZIP que falla; id que no se puede guardar; registro viejo sin id, ilegible o de otra URL (D4, D5)
- [X] T008 [US1] Definir en `packages/clients/dspace_import.py` los modelos `SafBatch`, `ImportLaunch` e `ImportResult`. Restricciones en `data-model.md`: `SafBatch.saf_dir`, `SafBatch.collection`, `SafBatch.exclude_bitstreams`, `ImportLaunch.launched_at`, `ImportLaunch.base_url`, `ImportLaunch.process_id`, `ImportResult.status`, `ImportResult.process_id`, `ImportResult.mapfile`. La identidad del lote usa el cálculo actual de `_launch_marker_path` (`packages/bulk_import/nodes/import_node.py`)
- [X] T009 [US1] Fijar en `tests/unit/clients/test_dspace_import.py` el nombre del registro de un SAF conocido, calculado con el código actual, para comprobar que los registros existentes se reconocen
- [X] T010 [US1] Implementar el registro en `packages/clients/dspace_import.py`: creación exclusiva bajada a disco, escritura atómica de `ImportLaunch.process_id` (`data-model.md`), lectura tolerante y borrado
- [X] T011 [US1] Implementar `SafImporter.import_batch` en `packages/clients/dspace_import.py` con el orden de D4 y la rama de lote ya enviado de D5. Incluye `zip_saf` y una primera versión de `wait_for_process` (`contracts/dspace-client.md`), con plazo y sin tolerancia a cortes

**Checkpoint**: T007 y T009 en verde; ningún escenario produce más de un envío.

---

## Phase 4: User Story 2 - El operador sabe si falló o si tiene que verificar (P1)

**Goal**: resultado correcto y con el id del proceso ante cualquier falla.

**Independent Test**: tabla momento de la falla × respuesta de DSpace → resultado.

- [X] T012 [US2] Agregar a `tests/unit/clients/test_dspace_import.py` la tabla de respuestas del envío (D4), la espera con cortes de red y `5XX`, el vencimiento con reloj simulado, la sesión vencida durante la espera, un envío lento que acorta la espera (D6) el corte al bajar el mapfile y su repetición, el mapfile que no se puede listar, bajar ni escribir (D7) y las descargas lentas que no superan los 400 s
- [X] T013 [US2] Completar `wait_for_process` en `packages/clients/dspace_import.py` con la espera acotada de D6: tolerancia, plazo de 300 s con tope de 345 s desde el inicio y timeouts cortos por consulta
- [X] T014 [US2] Implementar en `packages/clients/dspace_import.py` la descarga y escritura atómica del mapfile, con `WARNING` y sin cambiar `ImportResult.status` (`data-model.md`), y el final del log si el proceso falla. Las descargas usan el timeout corto y el límite de 400 s de D6
- [X] T015 [US2] Implementar `SafImporter.dry_run` en `packages/clients/dspace_import.py`, con sus casos en `tests/unit/clients/test_dspace_import.py`: no deja registro, no descarga el mapfile y propaga las fallas de login y de envío
- [X] T016 Correr la suite unitaria y actualizar `packages/clients/README.md` y `tests/unit/clients/README.md`

**Commit 2**: `feat(clients): add DSpace client and SAF importer` (T003–T016). Nadie lo usa todavía.

---

## Phase 5: User Story 3 - La validación previa se comporta como hoy (P1), y cierre de US2

**Goal**: los tres nodos usan el cliente nuevo, con los mismos codes salvo FR-008.

**Independent Test**: los escenarios actuales de `tests/unit/test_dspace_import_flow.py` pasan sobre el
grafo compilado.

- [X] T017 [US3] Adaptar `tests/unit/test_dspace_import_flow.py`: el DSpace simulado pasa a la capa del cliente y los escenarios se conservan. Sumar los casos de FR-008 (`405`, `408`, `429`, URL equivocada, login sin token)
- [X] T018 [US2] Agregar a `tests/unit/test_dspace_import_flow.py` los resultados de `ImportToDspace` con su code e id de proceso, y cambiar `test_import_is_never_launched_twice`: un solo envío y, en la segunda corrida, el resultado real si hay id
- [X] T019 [P] [US3] Ampliar `tests/unit/errors/test_service_codes.py` y `tests/unit/errors/test_escalation.py` con las tablas de D3, y ajustar `_emitted_codes` en `tests/unit/errors/test_error_contract.py`
- [X] T020 [US3] Crear `packages/bulk_import/clients/dspace.py`: lectura de `DSPACE_*` en cada intento y creación del cliente. Adaptar `tests/unit/utils/test_project_paths.py`
- [X] T021 [US3] Agregar las tablas de D3 en `packages/bulk_import/errors/service_codes.py`, usarlas en `dspace_classifier` (`packages/bulk_import/errors/classifiers.py`) y actualizar `packages/bulk_import/errors/profiles.py`. El `context` lleva `http_status` solo en los codes que lo aceptan. Actualizar en el mismo commit la skill `.claude/skills/manejo-errores/SKILL.md`: DSpace ya usa la jerarquía y tiene tablas por nodo
- [X] T022 [US3] Simplificar `packages/bulk_import/nodes/dspace_target_node.py`: valida el UUID, llama al cliente y deja escapar sus excepciones. `CHANGE_COLLECTION` no cambia
- [X] T023 [US3] Pasar `dry_run_import` en `packages/bulk_import/nodes/import_node.py` a `SafImporter.dry_run`. `ApproveImport` y el resumen del lote no cambian
- [X] T024 [US2] Pasar `import_to_dspace` en `packages/bulk_import/nodes/import_node.py` a `SafImporter.import_batch`, traducir el resultado y borrar del nodo el registro de envío y el guardado del mapfile
- [X] T025 [US3] Borrar `packages/bulk_import/clients/dspace_import_client.py` y adaptar los casos de DSpace de `tests/integration/clients/test_hung_services.py`, sin correrlos
- [X] T026 Correr la suite unitaria y pasar el agente `code-reviewer` con `plan.md` sobre los cambios de esta fase

**Commit 3**: `refactor(import): use the DSpace client from packages/clients` (T017–T026).

---

## Phase 6: User Story 1, parte 2 - «Retomar» desde la plataforma (P1)

**Goal**: un run cortado durante la importación se puede retomar sin reenviar el lote.

**Independent Test**: un run huérfano o fallido en `ImportToDspace` queda retomable.

- [ ] T027 [US1] Cambiar en `tests/unit/platform/test_imports_contract.py` los casos de `orphan_outcome`: devuelve solo el mensaje y no distingue `ImportToDspace`
- [ ] T028 [US1] Aplicar D8 en `packages/platform/imports/__init__.py`, `apps/worker/pipeline_runner.py` y `apps/worker/tasks.py`, y actualizar el comentario de `current_node` en `packages/platform/db/models/runs.py`. Actualizar en el mismo commit `docs/platform/importaciones.md` (estados, N4) y `docs/platform/worker.md`
- [ ] T029 [US1] Cambiar el caso de N4 en `tests/integration/imports/test_import_runner.py` (y su `README.md`) para que espere un run retomable, sin correrlo
- [ ] T030 [US1] Correr la suite unitaria y comprobar que `grep -rn NON_RESUMABLE packages apps tests` no encuentra nada

**Commit 4**: `feat(platform): allow resuming runs interrupted during the DSpace import` (T027–T030).

---

## Phase 7: User Story 4 - Un solo cliente para el pipeline y el MCP (P2)

**Goal**: el MCP usa el cliente compartido y el pipeline no depende de `mcps/`.

**Independent Test**: las tools coinciden con la referencia y la imagen carga el cliente.

- [ ] T031 [P] [US4] Crear `tests/unit/test_dspace_mcp_contract.py`: tools iguales a `tests/fixtures/dspace_mcp_tools.json` (copia de `mcp-tools-baseline.json`), listadas por `tests/fixtures/dump_mcp_tools.py` en un proceso aparte con el `PYTHONPATH` de la imagen; texto del error con status y sin conexión; claves de respuesta de la importación, también al vencer la espera
- [ ] T032 [US4] Migrar `mcps/dspace_mcp/src/main.py` y los módulos de `mcps/dspace_mcp/src/tools/` a `packages.clients.dspace` y `ServiceError` (D10), con un helper común para el texto del error. Borrar `mcps/dspace_mcp/src/dspace_client.py` y `tests/unit/clients/test_dspace_client_timeout.py`. Conservar las reglas propias de cada captura, como el `204` de `workflow.py`
- [ ] T033 [US4] Reemplazar en `mcps/dspace_mcp/src/tools/import_tools.py` y `mcps/dspace_mcp/src/tools/export.py` el acceso a funciones privadas por los métodos públicos del cliente, `zip_saf` y `wait_for_process`, sin cambiar claves ni textos de respuesta
- [ ] T034 [US4] Construir la imagen del MCP desde la raíz: `mcps/dspace_mcp/Dockerfile`, `mcps/dspace_mcp/requirements.txt`, `mcps/dspace_mcp/docker-compose.yml` (con la ruta del volumen relativa) y `docker-compose.yml` (D10). La imagen define `PYTHONPATH=/app:/app/src`
- [ ] T035 [P] [US4] Agregar a `tests/unit/test_package_boundaries.py` que nada en `packages/` ni `apps/` importa `mcps`, y ajustar `CAPTURED_LOGGERS` en `tests/unit/platform/test_pipeline_events.py`
- [ ] T036 [US4] Sacar `mcps` de `deploy/docker/app.Dockerfile`, del volumen de `worker-pipeline` en `docker-compose.platform.yml` y de `CAPTURED_LOGGERS` en `apps/worker/pipeline_runner.py` (D11)
- [ ] T037 [US4] Actualizar el import de `DSpaceClient` en `tests/integration/subgraphs/test_export_subgraph.py`, sin correrlo
- [ ] T038 [US4] Correr la suite unitaria, construir la imagen y comparar sus tools con la sección 2 de `specs/020-dspace-import-client/quickstart.md`, y pasar el agente `code-reviewer` con `plan.md`

**Commit 5**: `refactor(mcp): use the shared DSpace client` (T031–T038).

---

## Phase 8: Polish

- [ ] T039 [P] Actualizar lo que cambia por sacar `mcps/` del pipeline en `docs/platform/importaciones.md` (eventos), `docs/platform/worker.md` y `docs/platform/arquitectura.md`, y `docs/adr/0005-pipeline-en-worker.md`
- [ ] T040 [P] Actualizar `tests/unit/README.md`, `tests/unit/errors/README.md`, `tests/unit/platform/README.md` y `tests/docs/inventario_tests.md`
- [ ] T041 [P] Actualizar `specs/ROADMAP.md`: enlace de la 020 y, en la 043, quitar «Retomar» al run cuyo `work/` se borre (R1)
- [ ] T042 Correr `mkdocs build --strict`, la suite unitaria y la sección 1 de `specs/020-dspace-import-client/quickstart.md`
- [ ] T043 Avisar al usuario y, con su permiso, correr `make test-flow` una vez e informar el resultado
- [ ] T044 Ofrecer al usuario la prueba manual de la sección 4 de `specs/020-dspace-import-client/quickstart.md`, que crea ítems en el DSpace local

**Commit 6**: `docs: document the DSpace client extraction` (T039–T042).

---

## Dependencies & Execution Order

```text
Foundational → US1 (cliente) → US2 (cliente) → US3 y cierre de US2 (nodos) ─┬→ US1 (Retomar) ─┐
                                                                            └→ US4 (MCP) ─────┴→ Polish
```

- US1 y US2 comparten `packages/clients/dspace_import.py`: van en orden.
- US3 espera a US2 porque los nodos se cambian juntos al borrar el cliente viejo.
- La fase 6 no puede ir antes que la 5: sin el id guardado, retomar solo daría «desconocido».
- US4 depende técnicamente de la fase 2, pero borra un cliente que el pipeline usa hasta la 5.
- Las fases 6 y 7 tocan `apps/worker/pipeline_runner.py`: no hacerlas a la vez.

## Parallel Example

```text
Fase 2:  T003 (test_http_errors.py) y T004 (test_dspace_client.py)
Fase 5:  T019 (tests de errores) junto con T017
Fase 7:  T031 (contrato del MCP) y T035 (fronteras)
Fase 8:  T039, T040 y T041
```

## Implementation Strategy

- **MVP**: fases 2 a 6. Entrega lo que ve el operador: un solo envío, resultados correctos y
  «Retomar».
- **Después**: fase 7 (MCP), sin cambios para el operador, y la documentación.
- Parar en cada «Commit» para que el usuario revise.
