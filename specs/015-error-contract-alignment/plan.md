# Implementation Plan: Plataforma alineada con el contrato de errores

**Branch**: `feature/platform-base` | **Date**: 2026-12-21 | **Spec**: [spec.md](./spec.md)

## Summary

La plataforma queda alineada con el contrato de errores que trajo `develop`. Son tres piezas, cada
una independiente:

1. **Permisos (US1).**
   - Permiso `hitl:error_review` mapeado al HITL genérico `error_review`.
   - Se retiran `hitl:dedup_review` y `hitl:dspace_target`.
   - La migración `0006` reasigna esos permisos en los roles y cierra los runs que quedaron
     pausados en HITL de tipos que ya no existen.
2. **Bitácora del run (US2).**
   - El worker emite el `node_error` de `progress` en forma estructurada y un evento `recovery`
     nuevo con los pasos de recuperación de cada tarea, agrupados y deduplicados.
   - La investigación encontró un bug: el worker descarta las tareas `__error_handler__<nodo>`. La
     mayoría de los errores de servicios nunca llegaban a la bitácora, así que el arreglo es parte
     de esta pieza.
3. **Entorno (US3).** `.env.pipeline.example` y el compose quedan con las variables que lee el
   grafo.

No hay cambios en `core/` ni en el esquema de la base.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: FastAPI, Jinja2 + HTMX (vendorizado), Procrastinate, SQLAlchemy 2 async, Alembic, LangGraph 1.2.24

**Storage**: PostgreSQL. Schema `app`: `permissions`, `role_permissions`, `approval_requests`, `runs`, `run_events`, `audit_events`. Ninguna tabla nueva.

**Testing**: pytest. Tests unitarios en `tests/unit/platform/` con dependencias sobrescritas; la migración se prueba contra la base real solo si el usuario lo pide.

**Target Platform**: Linux, contenedores `api`, `worker` y `worker-pipeline` (docker-compose.platform.yml)

**Project Type**: monolito modular web (`apps/` + `packages/`) que ejecuta el grafo de `core/`

**Performance Goals**: sin metas nuevas. Los eventos `recovery` no pueden sumar más de 200 filas por tramo.

**Constraints**:
- La imagen 1 no importa `core` (D2, `test_image_boundary`).
- Ningún evento guarda el estado del grafo (D12.2).
- Las migraciones son sync y usan SQL directo.

**Scale/Scope**: unos 10 archivos de código de la plataforma, 1 migración nueva, 2 archivos de configuración y 5 documentos.

## Constitution Check

*GATE: antes de la fase 0 y otra vez después del diseño.*

| Principio | Cómo se cumple | Estado |
|---|---|---|
| I. Aprobación antes de cambiar código | Ciclo Spec Kit con aprobación entre fases; sin commits salvo pedido | ✅ |
| II. Grafo modular / `core` sin reestructurar | No se toca `core/`; `PIPELINE_STEPS` no cambia | ✅ |
| III. Contrato de errores | La plataforma muestra `ErrorContract` y `RecoveryEvent` sin reinterpretarlos; el fallo de los runs cerrados por la migración queda en el estado del run y en sus `run_events`; no hay reintentos automáticos | ✅ |
| IV. Tests por niveles | Tests unitarios offline para eventos, mapeo de permisos y plantilla; la migración contra Postgres y el run real solo si el usuario lo pide; los tests nuevos se documentan en `tests/unit/platform/README.md` y se verifica `mkdocs build --strict` | ✅ |
| V. LLMs y servicios encapsulados | Sin cambios | ✅ N/A |
| VI. Trazabilidad y supervisión humana | Cada `interrupt` sigue siendo un `approval_request`; el cierre de runs por migración se audita (`imports.closed_by_migration`); la reanudación no cambia | ✅ |
| VII. Monolito modular | `pipeline_events.py` sigue sin importar `core` (duck typing); los cambios de datos van en una migración Alembic | ✅ |
| VIII. Autorización por permisos | Cada kind de `core` tiene permiso (test sin xfail); un kind sin mapear queda reservado a admin; se autoriza con `required_permission` | ✅ |
| IX. Configuración por entorno | El ejemplo lista cada variable que lee el grafo; las obligatorias tienen valor y las opcionales explican su default | ✅ |
| Estilo: ADR y docs | No hay decisión de arquitectura nueva (se extiende D6 y D12): no hace falta ADR; `docs/platform/` se actualiza en el mismo cambio | ✅ |

**Re-check después del diseño:** sin violaciones. Hay una sola modificación de algo ya aplicado: las
dos líneas de la migración `0005` que pasan a una lista literal ([research R7](research.md#r7-migración-de-permisos-y-de-solicitudes-viejas-fr-003-fr-003a)).
No cambia su upgrade y corrige su downgrade. No hace falta anotarla en Complexity Tracking.

## Project Structure

### Documentation (this feature)

```text
specs/015-error-contract-alignment/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   ├── run-events.md
│   └── hitl-permissions.md
├── checklists/requirements.md
└── tasks.md             # /speckit-tasks
```

### Source Code (repository root)

```text
packages/platform/
├── rbac/permissions.py              # HITL_ERROR_REVIEW; fuera dedup_review y dspace_target
├── approvals/models.py              # KIND_PERMISSIONS
├── runs/models.py                   # RunEventType.RECOVERY
└── db/migrations/versions/
    ├── 0005_importaciones_y_aprobaciones.py   # downgrade con lista literal
    └── 0006_permiso_error_review.py           # nueva

apps/worker/
├── pipeline_events.py               # error_summary, recovery_payloads, SegmentTracker (reglas puras del bucle tasks)
└── pipeline_runner.py               # usa SegmentTracker y persiste lo que devuelve

apps/web/
├── rendering.py                     # filtros recovery_level_label / recovery_outcome_label
└── templates/partials/run_event.html  # rama 'recovery'; node_error dict o str

tests/unit/platform/
├── test_hitl_forms.py               # fuera el xfail
├── test_migrations.py               # estructura de 0005/0006 (nuevo)
├── test_pipeline_events.py          # node_error, recovery, agrupación, handler
├── test_permissions.py              # catálogo y roles de sistema
├── test_import_pages.py             # usa error_review / HITL_ERROR_REVIEW
├── test_web_pages.py                # la bitácora dibuja recovery y node_error
└── README.md                        # documenta los tests nuevos

.env.pipeline.example, docker-compose.platform.yml
docs/platform/{hitl.md, auth-rbac.md, importaciones.md}
specs/011-hitl-inbox/spec.md, specs/014-core-env-decoupling/spec.md   # Assumptions
```

**Structure Decision**: se respeta el monolito modular existente. La lógica pura de traducción
stream → eventos queda en `apps/worker/pipeline_events.py`, que se prueba sin base ni `core`. El
runner solo orquesta y persiste.

## Diseño

### D-A. Permisos (FR-001 a FR-005, FR-003a)

1. **Catálogo** (`permissions.py`):
   - se agrega `HITL_ERROR_REVIEW = "hitl:error_review"`;
   - salen `HITL_DEDUP_REVIEW` y `HITL_DSPACE_TARGET`;
   - `HITL_PERMISSIONS` queda con los tres que siguen vigentes.
2. **Mapeo:** `KIND_PERMISSIONS` = `{validate_regex, error_review, approve_import}` → su permiso.
3. **Migración `0006`**, en este orden (detalle en [research R7–R8](research.md)):
   1. crear `hitl:error_review` con un `INSERT` propio (no `seed_permissions()`, ver
      [research R7](research.md#r7-migración-de-permisos-y-de-solicitudes-viejas-fr-003-fr-003a))
      y dárselo a `admin`;
   2. dar `hitl:error_review` a los roles que tenían alguno de los permisos viejos;
   3. pasar a `hitl:error_review` las `error_review` pendientes guardadas con el permiso de
      respaldo `admin:roles.manage`;
   4. cerrar los runs con solicitudes pendientes de tipos viejos (solicitudes `cancelled`, run
      `failed` no retomable, `run_events` de `error` y `status`, auditoría);
   5. borrar los permisos viejos.

   Downgrade simétrico, sin reabrir runs.
4. **Migración `0005`:** el downgrade usa la lista literal de los cinco códigos que creó.
5. **Tests:** se quita el `xfail`. `test_import_pages.py` pasa a `error_review` /
   `HITL_ERROR_REVIEW`. Un test de `permissions` verifica que los dos permisos viejos no están y
   que `catalogador` y `revisor` tienen `hitl:error_review`. Test unitario de la migración (D1 del
   análisis): cadena de revisiones `0005 → 0006`, códigos literales en `0006` y en el downgrade de
   `0005` (sin importar el catálogo) y lista de kinds viejos. El test contra Postgres
   (upgrade → downgrade → upgrade) queda en `tests/integration/platform/`, solo si el usuario lo pide.

### D-B. Eventos del run (FR-006 a FR-011)

**`pipeline_events.py`** (funciones puras, sin `core`):

- `error_summary(err) -> dict | None`: `{code, category, message}` leído con
  `model_dump(mode="json")` o de un dict. `message` se trunca a `MAX_LOG_LENGTH`.
- `progress_payload(...)`: usa `error_summary` para `node_error`.
- `handled_node(name) -> str | None`: si `name` empieza con `__error_handler__`, devuelve el nodo
  original.
- `recovery_payloads(result, *, namespace, seen_ids) -> list[dict]`, en este orden:
  1. toma `result["recovery_events"]`;
  2. descarta los ids que ya están en `seen_ids` y agrega los nuevos;
  3. descarta los `reported`;
  4. agrupa por `(node, level, outcome, code)`;
  5. arma el payload del [contrato](contracts/run-events.md) con `message` en español.
- Etiquetas: `RECOVERY_LEVEL_LABELS` y `RECOVERY_OUTCOME_LABELS`. Las usa `message` y las exponen
  los filtros de la web, para no repetirlas.

**`SegmentTracker`** (en `pipeline_events.py`, puro: sin base, sin `core`; hallazgo D2 del
análisis). Concentra las reglas del bucle `tasks` y devuelve los eventos que hay que persistir:

- `on_task_start(chunk)`: guarda `t0` por id de task y `current_node`.
- `on_task_end(namespace, chunk) -> list[(RunEventType, payload)]`:
  - nodo hoja que termina **con** `error` → `failing[nodo] = t0`, `failed_node = nodo`, sin eventos;
  - `__error_handler__<nodo>` que termina **sin** error → `progress` de `<nodo>` (duración desde
    `failing.pop(nodo)`) + sus `recovery`, y `failed_node = None`;
  - `__error_handler__<nodo>` que termina **con** error → sin eventos (la excepción escapa);
  - nodo hoja sin error ni interrupt → `progress` + sus `recovery`;
  - subgrafos y otros nombres internos → sin eventos.
- Deduplicación por id (`seen_ids`) y tope de `recovery` por tramo (`MAX_LOG_EVENTS_PER_SEGMENT`),
  con el contador de omitidos.
- `closing_events()`: el `log` WARNING de eventos de recuperación omitidos, si hubo.
- Expone `failed_node` y `current_node`; el reloj es inyectable para los tests.

**`pipeline_runner.py`**: el bucle `tasks` solo llama al tracker, persiste lo que devuelve y
actualiza `current_node` en la base; al cerrar el tramo persiste `closing_events()`. El manejo de
excepciones usa `tracker.failed_node or tracker.current_node`.

**Web:**

- Se agrega `RunEventType.RECOVERY`.
- `run_event.html` gana la rama `recovery`: nivel y resultado con los filtros, `count` si es mayor
  que 1, code, intentos y duración.
- El `node_error` del `progress` se dibuja como «CODE (categoría): mensaje» si es un dict, o como
  texto si es un evento viejo.

### D-C. Entorno (FR-012 a FR-016)

**`.env.pipeline.example`:**

- Sale la sección de memoria episódica. `CUSTOM_REGEX_FILE` se mueve a una sección «Estado
  compartido del pipeline».
- Sale `HF_TOKEN`.
- Se agrega una sección «Ajustes de concurrencia y tiempos (opcionales)» con las 7 variables
  comentadas y su default.
- `METADATA_EXTRACTOR_API_URL=http://localhost:8001` y `METADATA_EXTRACTOR_MCP_URL=http://localhost:8005`.
- El comentario de DSpace pasa a: «Se leen en cada intento; si DSpace las rechaza, el run termina
  con DSPACE_AUTH_REJECTED: corregilas y lanzá la importación de nuevo.»

**`docker-compose.platform.yml`:** salen `EPISODIC_MEMORY_DIR` y `HF_HOME` del `worker-pipeline`.

### D-D. Documentación (FR-017)

- `hitl.md`: §1, la tabla del [contrato](contracts/hitl-permissions.md); §2, los tres `hitl:*`;
  §6, `error_review` / `provide_manual_csv`.
- `auth-rbac.md`: tabla de permisos.
- `importaciones.md`: §6, `progress.node_error` y `recovery`; N6, nota de que se reemplazó por
  `hitl:error_review`.
- Specs 011 y 014: Assumptions actualizados.
- `tests/unit/platform/README.md`: tests nuevos.

## Orden de implementación sugerido

Cada paso deja `pytest tests/unit` en verde y se puede revisar por separado:

1. **D-A** (permisos y migración): saca el xfail.
2. **D-B** (eventos y bitácora).
3. **D-C** (entorno).
4. **D-D** (docs) y `mkdocs build --strict`.

## Riesgos

- **El handler como tarea con nombre interno (`__error_handler__<nodo>`)** es un detalle de
  LangGraph 1.2. Si cambia en otra versión, el test unitario con chunks armados a mano no lo
  detectaría.
  - **Mitigación:** extender `tests/integration/imports/test_import_runner.py` con un grafo de
    prueba real con `error_handler` (solo si el usuario lo pide). Las reglas en sí se prueban offline
    en `SegmentTracker`.
- **La migración `0006` cierra runs de usuarios.** En una base de desarrollo probablemente no haya
  ninguno.
  - **Mitigación:** el cierre queda auditado y explicado en la bitácora de cada run.

## Complexity Tracking

Sin violaciones de la constitución que justificar.
