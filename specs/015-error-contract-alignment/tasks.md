---
description: "Tareas de la spec 015: plataforma alineada con el contrato de errores"
---

# Tasks: Plataforma alineada con el contrato de errores

**Input**: documentos de diseño en `specs/015-error-contract-alignment/`

**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md),
[data-model.md](data-model.md), [contracts/](contracts/), [quickstart.md](quickstart.md)

**Tests**: obligatorios por el principio IV de la constitución (todo cambio de comportamiento con
tests unitarios offline). Dentro de cada historia van antes que la implementación y tienen que
fallar primero.

**Organization**: por historia; cada una se implementa, prueba y revisa por separado (un commit por
historia si el usuario lo pide).

## Format: `[ID] [P?] [Story] Description`

- **[P]**: se puede hacer en paralelo (archivos distintos, sin dependencias pendientes)
- **[Story]**: historia de la spec (US1, US2, US3)

---

## Phase 1: Setup

**Purpose**: línea de base antes de tocar nada.

- [X] T001 Correr `pytest tests/unit -m "not eval and not llm_eval"` y anotar la línea de base (hoy:
  1254 passed, 3 xfailed, uno de ellos `tests/unit/platform/test_hitl_forms.py::test_every_hitl_kind_in_core_has_a_permission`)

---

## Phase 2: Foundational

No hay prerrequisitos compartidos: las tres historias tocan archivos distintos. US1 → US2 → US3 es
solo el orden de prioridad.

---

## Phase 3: User Story 1 - Resolver desde la bandeja la revisión de un error (Priority: P1) 🎯 MVP

**Goal**: el HITL `error_review` se resuelve con el permiso nuevo `hitl:error_review`, sin
administrador; se retiran los permisos viejos y la migración cierra los runs huérfanos.

**Independent Test**: los tests unitarios de permisos y de la bandeja pasan sin `xfail`; contra
Postgres (solo si el usuario lo pide), `alembic upgrade head` / `downgrade -1` se comporta como
dice [quickstart.md §3](quickstart.md).

### Tests for User Story 1

- [X] T002 [P] [US1] Quitar el `@pytest.mark.xfail` de `test_every_hitl_kind_in_core_has_a_permission`
  en `tests/unit/platform/test_hitl_forms.py` (tiene que fallar hasta T005)
- [X] T003 [P] [US1] Agregar en `tests/unit/platform/test_permissions.py` un test que verifique el
  catálogo de [data-model.md › Catálogo de permisos](data-model.md#catálogo-de-permisos-apppermissions):
  `hitl:error_review` presente, `hitl:dedup_review` y `hitl:dspace_target` ausentes de
  `PERMISSIONS`, y `catalogador` y `revisor` con los tres `hitl:*` de `HITL_PERMISSIONS`; y otro
  que verifique `KIND_PERMISSIONS` según [data-model.md › Mapeo kind → permiso](data-model.md#mapeo-kind--permiso-kind_permissions)
  (incluido que `dedup_error_review` cae en `UNMAPPED_KIND_PERMISSION`)
- [X] T004 [P] [US1] Cambiar en `tests/unit/platform/test_import_pages.py` el dato de prueba de
  `kind="dedup_error_review"` / `HITL_DEDUP_REVIEW` a `kind="error_review"` / `HITL_ERROR_REVIEW`
- [X] T004a [P] [US1] Crear `tests/unit/platform/test_migrations.py` (hallazgo D1): carga `0005` y
  `0006` por ruta (sin base); verifica la cadena `down_revision` 0005 → 0006, que ninguna de las dos
  importe `packages.platform.rbac.permissions`, que `0006` declare los códigos literales
  `hitl:error_review`, `hitl:dedup_review` y `hitl:dspace_target` y los kinds viejos
  `dedup_error_review` y `dspace_target_review`, y que el downgrade de `0005` use su lista literal
  de cinco códigos

### Implementation for User Story 1

- [X] T005 [US1] En `packages/platform/rbac/permissions.py`: agregar `HITL_ERROR_REVIEW =
  "hitl:error_review"` con su descripción ([data-model.md › Catálogo de permisos](data-model.md#catálogo-de-permisos-apppermissions)),
  quitar `HITL_DEDUP_REVIEW` y `HITL_DSPACE_TARGET` de las constantes, de `HITL_PERMISSIONS` y de
  `PERMISSIONS`; actualizar el docstring si lista permisos
- [X] T006 [US1] En `packages/platform/approvals/models.py`: `KIND_PERMISSIONS` con
  `validate_regex`, `error_review` y `approve_import` ([contracts/hitl-permissions.md](contracts/hitl-permissions.md))
- [X] T007 [US1] En `packages/platform/db/migrations/versions/0005_importaciones_y_aprobaciones.py`:
  el `downgrade()` usa la lista literal de los códigos que creó la 0005
  (`workflow:bulk_import.run`, `hitl:validate_regex`, `hitl:dedup_review`, `hitl:dspace_target`,
  `hitl:approve_import`) en lugar de importar `HITL_PERMISSIONS` (research R7); el upgrade no cambia
- [X] T008 [US1] Crear `packages/platform/db/migrations/versions/0006_permiso_error_review.py`
  (`down_revision` = la 0005), con códigos literales y en este orden (research R7–R8,
  [data-model.md › Solicitudes y runs afectados](data-model.md#solicitudes-y-runs-afectados-fr-003a)):
  1. `seed_permissions(op.get_bind())`;
  2. dar `hitl:error_review` a todo rol con `hitl:dedup_review` o `hitl:dspace_target`
     (`INSERT … SELECT … ON CONFLICT DO NOTHING`);
  3. runs en `waiting_approval` con alguna solicitud `pending` de `kind IN ('dedup_error_review',
     'dspace_target_review')`: todas sus solicitudes `pending` → `cancelled`; el run → `failed`,
     `resumable=false`, `finished_at=now()`, `error=<mensaje de R8>`; insertar `run_events`
     `error {message}` y `status {"status": "failed"}`; insertar `audit_events`
     `imports.closed_by_migration` con `actor_id NULL`, `target=<run_id>` y
     `data {"migration": "0006", "kinds": [...]}`;
  4. borrar los dos permisos viejos.

  `downgrade()`: recrear los dos permisos viejos con sus descripciones originales y asignarlos a
  los roles que tienen `hitl:error_review`; pasar las solicitudes `pending` con
  `required_permission='hitl:error_review'` a `admin:roles.manage`; borrar `hitl:error_review`;
  no reabrir runs
- [X] T009 [US1] Correr `pytest tests/unit/platform -m "not eval and not llm_eval"`: T002–T004a en
  verde, sin `xfail` en la plataforma
- [X] T009a [P] [US1] (Opcional, **solo si el usuario lo pide**) Test de integración de la
  migración contra Postgres en `tests/integration/platform/`: upgrade → downgrade → upgrade con un
  run en `waiting_approval` y una solicitud `dedup_error_review` pendiente

**Checkpoint**: US1 completa. Un `catalogador` puede resolver `error_review` (verificable en el
run real del quickstart §4).

---

## Phase 4: User Story 2 - Entender en la bitácora qué falló y cómo se recuperó (Priority: P2)

**Goal**: el `progress` muestra el error estructurado; el worker deja de perder la tarea
`__error_handler__<nodo>` y emite eventos `recovery` agrupados, deduplicados y con tope; la web los
dibuja.

**Independent Test**: los tests de `tests/unit/platform/test_pipeline_events.py` y de la bitácora
en `test_web_pages.py` pasan con chunks y eventos armados a mano; en el run real, la bitácora
coincide con [quickstart.md §4](quickstart.md).

### Tests for User Story 2

- [X] T010 [P] [US2] En `tests/unit/platform/test_pipeline_events.py`: reemplazar
  `test_node_error_of_the_node_is_reported` por tests de `error_summary` / `progress_payload` para
  los campos `data-model.md › progress.node_error.code`, `.category` y `.message` (≤ 2000
  caracteres): con un objeto con `model_dump(mode="json")` (un doble, sin importar `core`), con un
  dict, con un dict al que le faltan `category` y `message` (no falla, muestra lo que hay) y con un
  mensaje largo; y que `context` y `escalations` nunca aparezcan en el payload
- [X] T011 [US2] En `tests/unit/platform/test_pipeline_events.py`: tests de `recovery_payloads` para
  los campos `data-model.md › recovery.level`, `.outcome`, `.code`, `.count`, `.attempts`,
  `.duration_s` y `.message` ([contracts/run-events.md](contracts/run-events.md)):
  - descarta `reported`;
  - agrupa 12 `quarantined` + 3 `resolved` de nivel 0 de un mismo nodo en 2 eventos con `count`;
  - `attempts` y `duration_s` toman el máximo del grupo;
  - no repite un id que ya está en `seen_ids` (y lo agrega al set);
  - devuelve `[]` si no hay eventos o si el resultado no es un dict;
  - `code=None` se muestra como «sin código» en `message`
- [X] T012 [US2] En `tests/unit/platform/test_pipeline_events.py`: tests de `SegmentTracker`
  (hallazgo D2) con chunks armados a mano y reloj falso:
  - nodo que falla + `__error_handler__<nodo>` que termina bien → `progress` del nodo original con
    la duración desde que empezó, `node_error` y sus `recovery`; `failed_node` queda en `None`;
  - `__error_handler__<nodo>` que termina con error → sin eventos y `failed_node` se conserva;
  - nodo que termina bien → `progress` y después `recovery`; sin pasos → solo `progress`;
  - un id ya visto en el tramo no se emite otra vez;
  - más de 200 `recovery` en el tramo → se cortan y `closing_events()` devuelve el `log` WARNING
    con la cantidad;
  - subgrafos, tasks con `interrupts` y nombres internos que no son handlers → sin eventos
- [X] T013 [P] [US2] En `tests/unit/platform/test_web_pages.py`, con
  `render_fragment("partials/run_event.html", event=...)`: dibuja un evento `recovery` con
  etiquetas en español y su `count`, un `progress` con `node_error` dict («CODE (categoría):
  mensaje») y un `progress` viejo con `node_error` string

### Implementation for User Story 2

- [X] T014 [US2] En `packages/platform/runs/models.py`: agregar `RunEventType.RECOVERY =
  "recovery"` con su comentario de payload
- [X] T015 [US2] En `apps/worker/pipeline_events.py`, sin importar `core` (research R5):
  - `error_summary()` para `data-model.md › progress.node_error.code / .category / .message`, y
    usarlo en `progress_payload()`;
  - `handled_node()` y `ERROR_HANDLER_PREFIX = "__error_handler__"`;
  - `RECOVERY_LEVEL_LABELS` y `RECOVERY_OUTCOME_LABELS`;
  - `recovery_payloads(result, *, namespace, seen_ids)` según research R2–R3, con los campos
    `data-model.md › recovery.node / .phase / .level / .outcome / .code / .count / .attempts /
    .duration_s / .message`;
  - `SegmentTracker` con las reglas de plan D-B (`on_task_start`, `on_task_end`,
    `closing_events`, `failed_node`, `current_node`, reloj inyectable);
  - actualizar el docstring del módulo
- [X] T016 [US2] En `apps/worker/pipeline_runner.py`: reemplazar la lógica del bucle `tasks` por
  `SegmentTracker`; persistir cada evento que devuelve; mantener `set_current_node` en la base al
  empezar un nodo hoja; persistir `closing_events()` al cerrar el tramo (junto al aviso de logs
  omitidos); en el `except`, usar `tracker.failed_node or tracker.current_node`
- [X] T017 [US2] En `apps/web/rendering.py`: filtros `recovery_level_label` y
  `recovery_outcome_label`, que reutilizan las etiquetas de `apps/worker/pipeline_events.py`
- [X] T018 [US2] En `apps/web/templates/partials/run_event.html`: rama `recovery` y `node_error`
  dict o string (contracts/run-events.md); si hace falta, un estilo mínimo en
  `apps/web/static/css/app.css`
- [X] T019 [US2] Correr `pytest tests/unit/platform` (T010–T013 en verde) e incluir
  `test_image_boundary.py` para confirmar que la imagen 1 sigue sin cargar `core`
- [X] T020 [US2] (Opcional, **solo si el usuario lo pide**) Extender
  `tests/integration/imports/test_import_runner.py` con un grafo de prueba que tenga un nodo con
  `error_handler`, y verificar que `run_segment` persiste `progress` con `node_error` y `recovery`
  para ese nodo (riesgo del plan: nombre interno `__error_handler__`)

**Checkpoint**: US2 completa. La bitácora muestra errores y recuperaciones, incluidos los errores
de servicios que hoy se pierden.

---

## Phase 5: User Story 3 - Entorno del pipeline sin variables obsoletas (Priority: P3)

**Goal**: el ejemplo de variables y el compose quedan con lo que lee el grafo (FR-012 a FR-016).

**Independent Test**: los `grep` de [quickstart.md §5](quickstart.md) dan el resultado esperado.

### Implementation for User Story 3

- [X] T021 [P] [US3] En `.env.pipeline.example` (plan D-C):
  - quitar la sección de memoria episódica (`EPISODIC_MEMORY_DIR`) y `HF_TOKEN`;
  - mover `CUSTOM_REGEX_FILE` a «Estado compartido del pipeline»;
  - agregar «Ajustes de concurrencia y tiempos (opcionales)» con `PDF_INGEST_MAX_CONCURRENCY` (1),
    `CURATION_MAX_CONCURRENCY` (5), `ENRICHMENT_MAX_CONCURRENCY` (3), `MINIO_CONNECT_TIMEOUT` (5),
    `MINIO_READ_TIMEOUT` (60), `MINIO_MAX_RETRIES` (2) y `SSL_CERT_FILE` (vacío: usa certifi),
    comentadas;
  - `METADATA_EXTRACTOR_API_URL=http://localhost:8001` y
    `METADATA_EXTRACTOR_MCP_URL=http://localhost:8005`;
  - reescribir el comentario de DSpace que menciona el HITL de revisión del destino
- [X] T022 [P] [US3] En `docker-compose.platform.yml`: quitar `EPISODIC_MEMORY_DIR` y `HF_HOME` del
  servicio `worker-pipeline`, y ajustar el comentario «Estado persistente del pipeline»
- [X] T023 [US3] Correr los `grep` de quickstart §5 y `docker compose -f docker-compose.platform.yml
  config -q` (valida el YAML sin levantar nada)

**Checkpoint**: US3 completa.

---

## Phase 6: Polish & Cross-Cutting Concerns

- [X] T024 [P] Actualizar `docs/platform/hitl.md`: §1 con la tabla de
  [contracts/hitl-permissions.md](contracts/hitl-permissions.md), §2 con los tres `hitl:*`, §6 con
  `error_review` / `provide_manual_csv`
- [X] T025 [P] Actualizar `docs/platform/auth-rbac.md` (tabla de permisos) y
  `docs/platform/importaciones.md` (§6: `progress.node_error` estructurado y evento `recovery`;
  N6: nota de que se reemplazó por `hitl:error_review`; mención de la migración 0006)
- [X] T026 [P] Actualizar el Assumptions de `specs/011-hitl-inbox/spec.md` (`error_review` con
  permiso desde la 015) y de `specs/014-core-env-decoupling/spec.md` (los textos del catálogo con
  `.env` se mantienen por decisión de la 015 porque no llegan al operador; el ejemplo de variables
  se completó en la 015)
- [X] T027 [P] Documentar los tests nuevos y modificados en `tests/unit/platform/README.md`
- [X] T028 Correr `pytest tests/unit -m "not eval and not llm_eval"` (sin `xfail` de la plataforma)
  y `mkdocs build --strict`
- [X] T029 Revisión con el agente `code-reviewer`, con [plan.md](plan.md) como referencia, antes de
  proponer commits
- [X] T030 (Opcional, **solo si el usuario lo pide**) Validar [quickstart.md §4](quickstart.md) con
  `make up` y la plataforma: run real resuelto desde la bandeja por un `catalogador` (SC-002, SC-003)
  — Hecho el 2026-12-21 (pasos 1–4 con `DSPACE_COLLECTION_NOT_FOUND`; el paso 5, `pdf_minio`, lo cubren los tests unitarios del agrupamiento)

---

## Dependencies & Execution Order

- **Setup (T001)** → cualquier historia.
- **US1 (T002–T009)**, **US2 (T010–T020)** y **US3 (T021–T023)** son independientes entre sí
  (archivos distintos); se hacen en orden de prioridad P1 → P2 → P3.
- **Polish (T024–T030)** después de las tres historias. T024–T027 en paralelo; T028 y T029 al
  final; T030 opcional.

### Dentro de cada historia

- US1: T002–T004a (tests, en paralelo) → T005 → T006 → T007 → T008 → T009; T009a opcional.
- US2: T010 → T011 → T012 (mismo archivo) y T013 en paralelo → T014 → T015 → T016 → T017 → T018 → T019; T020 opcional.
- US3: T021 y T022 en paralelo → T023.

## Parallel Example: User Story 2

```text
# T010–T012 comparten archivo (uno detrás de otro); T013 en paralelo
T010 → T011 → T012 en tests/unit/platform/test_pipeline_events.py
T013 en tests/unit/platform/test_web_pages.py
# Después de T015: T016 (runner), T017 (rendering) y T018 (plantilla) tocan archivos distintos
```

## Implementation Strategy

### MVP (solo US1)

1. T001 → T002–T009.
2. **Parar y validar:** sin `xfail` de la plataforma y `catalogador` resolviendo `error_review`.
   Ya cumple el primer criterio de cierre de la F2.

### Entrega incremental

1. US1 → commit `feat(platform): add hitl:error_review permission and retire legacy HITL permissions`
   (si el usuario lo pide).
2. US2 → commit `feat(platform): show error contract and recovery events in the run log`.
3. US3 → commit `chore(platform): align .env.pipeline.example with the pipeline`.
4. Polish → commit `docs(platform): document spec 015 changes`.

Cada commit deja `pytest tests/unit` en verde.
