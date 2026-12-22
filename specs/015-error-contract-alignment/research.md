# Research: Plataforma alineada con el contrato de errores (015)

Hallazgos de la fase 0. Los de LangGraph se verificaron con un grafo de prueba sobre
`langgraph 1.2.24` (la versión del `.venv`), con
`astream(stream_mode=["tasks", "updates"], subgraphs=True)`, el mismo modo que usa el worker.

## R1. Qué trae el stream `tasks` al terminar cada nodo

**Hallazgo (verificado):**

| Caso | Chunk de fin de tarea |
|---|---|
| Nodo que devuelve un dict | `name=<nodo>`, `result` = el dict que devolvió |
| Nodo que devuelve `Command(update=…, goto=…)` | `name=<nodo>`, `result` = el `update` del `Command` |
| Nodo dentro de un subgrafo | `namespace=("<Subgrafo>:<id>",)`, `result` = solo lo que escribió ese nodo |
| El subgrafo compilado | `name=<Subgrafo>`, `result` = el **estado entero** del subgrafo (con todos los `recovery_events`) |
| Nodo que lanza una excepción con `error_handler` | dos tareas: `name=<nodo>`, `result={}`, `error=<excepción>`; y después `name=__error_handler__<nodo>`, `result` = el `update` del `Command` del handler |

**Decisión:** leer `node_errors` y `recovery_events` del `result` de cada tarea hoja, como ya
se hace con `node_errors`, y tratar `__error_handler__<nodo>` como la conclusión del nodo `<nodo>`.

**Consecuencias:**

- Los subgrafos ya se descartan (`is_leaf_node`), así que su estado entero, con los eventos
  repetidos, nunca se procesa. Los eventos de un tramo llegan una sola vez desde las hojas.
- **Bug actual descubierto:** `is_leaf_node` descarta todo nombre que empieza con `__`, así que
  la tarea `__error_handler__<nodo>` se ignora. Hoy, cuando un nodo con perfil clasificador lanza
  una excepción (la mayoría de los errores de servicios: DSpace, deduplicador, crosswalk, MinIO),
  **ni el error ni los pasos de recuperación llegan a la bitácora**, y el nodo tampoco tiene
  evento `progress`, porque su tarea terminó con `error`. Además, el runner deja
  `failed_node = <nodo>` aunque el handler lo haya manejado. Si después escapa una excepción de
  otro lado, el mensaje del run culpa al nodo equivocado.
- **Corrección:** cuando termina `__error_handler__<nodo>` sin error, se emite el `progress` de
  `<nodo>` (con la duración desde que empezó `<nodo>` y su `node_error`) y sus eventos
  `recovery`, y se limpia `failed_node`.

**Alternativas descartadas:**

- Leer `recovery_events` del snapshot (`aget_state`) al cerrar el tramo: pierde el orden respecto
  de los `progress` y no sirve para la bitácora en vivo.
- Usar el modo `updates`: da lo mismo que `tasks` sin la duración ni el error de la tarea.

## R2. Unicidad de los pasos de recuperación (FR-008)

**Hallazgo:**

- Cada `RecoveryEvent` tiene un `id` (uuid4 hex).
- Los nodos hoja solo escriben eventos **nuevos**:
  - `report()`, `error_handler`, `track_recovery`, `HumanReview` y `FinalizePipeline` arman la
    lista con los eventos que generan en esa ejecución;
  - el reducer `merge_recovery_events` es el que evita duplicados en el estado.
- Un `HumanReview` interrumpido se reejecuta entero al reanudar, pero emite sus eventos después de
  `ask_human`, o sea, una sola vez, en el tramo de la reanudación.

**Decisión:** deduplicar por `id` dentro del tramo, con un set del runner, antes de agrupar. No
hace falta consultar los `run_events` anteriores: entre tramos, un evento solo se repetiría si un
nodo se reejecuta, y en ese caso es un paso nuevo con otro `id`, que tiene que aparecer.

**Alternativa descartada:** guardar los ids en el payload y consultarlos en la base. Agrega una
consulta por evento sin cubrir ningún caso real.

## R3. Agrupación (aclaración Q1)

**Decisión:**

- Se agrupan los eventos de **un mismo resultado de tarea** por `(level, outcome, code)`, después
  de quitar los `reported`.
- Cada grupo es un evento `recovery` con `count`.
- `attempts` y `duration_s` del grupo son el **máximo** entre sus pasos (el peor caso), o `null`
  si ninguno los tiene.

**Razón:**

- Cubre los PDFs de `PDFIngest`, que comparten nodo, nivel y resultado y no tienen code por PDF,
  sin una regla especial para ese nodo.
- En los demás nodos cada grupo tiene, en la práctica, un solo paso.

**Alternativa descartada:** agrupar solo los de `PDFIngest` por nombre de nodo. Es frágil ante
cambios en `core`.

## R4. Tope por tramo (FR-009)

**Decisión:**

- Un contador propio de eventos `recovery` por tramo, con el mismo tope que los logs
  (`MAX_LOG_EVENTS_PER_SEGMENT = 200`), dentro de `SegmentTracker` (plan D-B), que también hace
  la deduplicación y el manejo de las tareas del handler.
- Al superarlo se cuenta lo omitido y, al cerrar el tramo, se registra un `log` WARNING con la
  cantidad, igual que con los logs.

**Razón:** con la agrupación, el tope casi nunca se alcanza; queda como red de seguridad.

## R5. Frontera de imágenes (D2)

**Hallazgo:** `tests/unit/platform/test_image_boundary.py` verifica que importar
`apps.worker.pipeline_runner` (y la api) no cargue `core`.

**Decisión:**

- `pipeline_events.py` lee `ErrorContract` y `RecoveryEvent` por *duck typing*:
  `model_dump(mode="json")` si el objeto lo tiene, o directamente si ya es un dict (por ejemplo,
  en tests o con un checkpoint deserializado).
- No se importa `core.errors`.
- La categoría se toma como string (`ErrorCategory` es un `str` Enum, así que `model_dump(mode="json")`
  ya da `"human_recoverable"`).

## R6. Forma del `node_error` en `progress` (FR-006)

**Decisión:**

- El payload pasa de `node_error: str` (el repr de pydantic) a
  `node_error: {code, category, message}`, con `message` truncado a `MAX_LOG_LENGTH`.
- No se copian `context` ni `escalations`: pueden traer rutas y respuestas largas, y la D12.2 pide
  guardar lo mínimo.
- La plantilla sigue mostrando un `node_error` string, para los eventos viejos que ya están en la
  base.

## R7. Migración de permisos y de solicitudes viejas (FR-003, FR-003a)

**Hallazgos:**

- `seed_permissions()` es idempotente: inserta los permisos y roles de sistema que falten, pero
  **no borra** nada ni agrega permisos a roles que no son de sistema.
- `app.role_permissions.permission_id` tiene `ON DELETE CASCADE`: borrar un permiso borra sus
  asignaciones.
- `approval_requests.required_permission` se guarda al crear la solicitud. La api y la web
  autorizan con esa columna, no recalculan el mapeo.
- La migración `0005` importa `HITL_PERMISSIONS` en vivo. Si la lista cambia, el downgrade de
  `0005` borra códigos distintos de los que creó.
- `audit_events.actor_id` admite nulo: una acción del sistema se registra con `actor_id = NULL`.
- Las acciones existentes siguen el formato `<área>.<verbo>` (`imports.cancelled`,
  `imports.resumed`).

**Decisión (migración `0006`):**

- Usa códigos **literales** (no constantes del catálogo) y SQL directo en una sola transacción:
  1. Crea `hitl:error_review` con un `INSERT … ON CONFLICT` propio y se lo da a `admin`.
  2. Agrega `hitl:error_review` a todo rol que tenga `hitl:dedup_review` o `hitl:dspace_target`.
  3. Pasa a `hitl:error_review` las solicitudes `error_review` pendientes guardadas con el
     permiso de respaldo `admin:roles.manage` (las que se crearon entre el merge de develop y
     esta migración, cuando el tipo no tenía permiso propio). Es el inverso del downgrade.
  4. Cierra los runs afectados (R8).
  5. Borra los dos permisos viejos (el cascade quita sus asignaciones).
- **Downgrade:**
  - recrea los dos permisos viejos y los asigna a los roles que tienen `hitl:error_review`;
  - pasa las solicitudes pendientes que pedían `hitl:error_review` a `admin:roles.manage`;
  - borra `hitl:error_review`;
  - no reabre runs.
- **Por qué no llama a `seed_permissions()`** (desvío del primer borrador del plan):
  `seed_permissions()` lee el catálogo **vivo** de `packages/platform/rbac/permissions.py`. Una
  migración aplicada tiene que hacer siempre lo mismo; si el catálogo cambia en una spec futura,
  la `0006` sembraría permisos que no le corresponden (o dejaría de sembrar el suyo). Por eso
  escribe su único permiso nuevo a mano. Los roles de sistema que no son `admin` lo reciben por
  el paso 2, porque ya tenían los permisos viejos. Las `0003` y `0005` siguen llamando a
  `seed_permissions()`; ese riesgo es previo a la 015 y queda fuera de su alcance.
- **Además:** `0005` pasa a usar la lista literal de los cinco códigos que creó, para que su
  downgrade siga siendo correcto. Es un cambio de dos líneas en una migración ya aplicada; no
  cambia su upgrade.

**Alternativa descartada:** cambiar solo `KIND_PERMISSIONS` y el catálogo y confiar en
`seed_permissions()`. No borra los permisos viejos ni migra los roles editados a mano.

## R8. Cierre de los runs con solicitudes de tipos viejos (FR-003a)

**Decisión:** en la `0006`, con SQL directo, porque las migraciones son sync y no usan el
servicio async:

1. **Runs afectados:** los `id` de los runs en `waiting_approval` con alguna solicitud `pending`
   de `kind IN ('dedup_error_review', 'dspace_target_review')`.
2. **Solicitudes:** todas las `pending` de esos runs pasan a `cancelled`.
3. **Run:** pasa a `status='failed'`, `resumable=false`, `finished_at=now()` y `error=<mensaje>`.
4. **Bitácora:** `run_events` recibe un `error` con el mensaje y un `status` con
   `{"status": "failed"}`, lo mismo que escribe `runs.fail_run`.
5. **Auditoría:** un `audit_events` por run, con `action='imports.closed_by_migration'`,
   `actor_id=NULL`, `target=<run_id>` y `data={"migration": "0006", "kinds": [...]}`.

**Mensaje:** «El pipeline cambió (contrato de errores) y esta revisión ya no existe. La
importación no se puede retomar: lanzala de nuevo.»

**Sin `pg_notify`:** los runs están en pausa, no hay un SSE esperando eventos nuevos, y quien
abra el run va a leer los eventos de la base.

## R9. Tipo de evento nuevo

**Hallazgo:** `run_events.type` es `String(64)` y `RunEventType` es un `StrEnum` de Python. El SSE
reenvía `event.type` tal cual.

**Decisión:** agregar `RunEventType.RECOVERY = "recovery"`. No hace falta migración de esquema.
La web lo dibuja en `partials/run_event.html` con dos filtros nuevos en `apps/web/rendering.py`:

- `recovery_level_label`: 0 «Reintento automático», 1 «Agente», 2 «Operador», 3 «Fatal / sin
  resolver»;
- `recovery_outcome_label`: resultado → texto en español.

## R10. Variables de entorno

**Hallazgos:**

- **Lo que lee el grafo y falta en el ejemplo:** `PDF_INGEST_MAX_CONCURRENCY`,
  `CURATION_MAX_CONCURRENCY` (default 5), `ENRICHMENT_MAX_CONCURRENCY` (default 3),
  `MINIO_CONNECT_TIMEOUT`, `MINIO_READ_TIMEOUT`, `MINIO_MAX_RETRIES` y `SSL_CERT_FILE` (si falta,
  usa `certifi`). Los defaults se copian de `core/utils/config.py` y `core/nodes/ingest_nodes.py`
  al escribir el ejemplo.
- **Valores para `make up`:** el extractor de metadatos escucha en `8001` y su MCP en `8005`
  (`.env.example` de `extraccion_metadatos`).

## R11. Documentación de tests

**Hallazgo:** los tests de la plataforma están documentados en `tests/unit/platform/README.md`,
que está en el `nav` de mkdocs.

**Decisión:** agregar ahí los tests nuevos y verificar con `mkdocs build --strict`.
