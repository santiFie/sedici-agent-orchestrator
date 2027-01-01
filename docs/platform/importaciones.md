# Importaciones masivas desde la plataforma

[← Índice](README.md)

Un usuario con el permiso `workflow:bulk_import.run` lanza desde la web una importación a SEDICI. El pipeline de `packages/bulk_import/` corre en el **worker-pipeline**, guarda su estado en PostgreSQL (checkpointer de LangGraph) y, cuando necesita una decisión humana, **se pausa sin ocupar el worker** hasta que alguien la resuelve desde la bandeja. Las decisiones de diseño están al final; el análisis de las opciones, en [plan-fase-2.md](plan-fase-2.md).

## 1. Recorrido completo

```mermaid
sequenceDiagram
  participant U as Navegador
  participant A as api (imagen 1)
  participant PG as PostgreSQL
  participant W as worker-pipeline (imagen 2)
  participant G as Grafo (bulk_import)
  U->>A: POST /imports (formulario + CSV)
  A->>A: valida parámetros y CSV (packages/csv_rules)
  A->>A: guarda los CSV en /data/runs/{id}/inputs
  A->>PG: runs (bulk_import, queued) + job bulk_import_start (lock run:{id})
  W->>PG: toma el job
  W->>G: astream(input, thread_id = run.id) con AsyncPostgresSaver
  G-->>W: cada nodo terminado
  W->>PG: run_events (progress) → SSE → navegador
  G-->>W: interrupt(HitlRequest)
  W->>PG: approval_requests (pending) + run waiting_approval
  Note over W: el job termina: el worker queda libre
  U->>A: bandeja → formulario → POST /approvals/{id}
  A->>A: valida la respuesta (JSON Schema de la opción)
  A->>PG: approval resolved + run queued + job bulk_import_resume
  W->>G: astream(Command(resume={interrupt_id: respuesta}))
  G-->>W: ... → FinalizePipeline
  W->>PG: run succeeded / cancelled / failed
  W->>W: borra work/ (si succeeded o cancelled)
```

Un run de importación son **varios jobs**: uno para empezar y uno por cada reanudación. Cada job ejecuta un **tramo** del grafo, desde el último checkpoint hasta que se pausa, termina o falla. El lock `run:{id}` garantiza que nunca corran dos tramos del mismo run a la vez.

## 2. Dónde está cada pieza

| Pieza | Archivo | Imagen |
|---|---|---|
| Casos de uso (lanzar, resolver, cancelar, retomar, artefactos) | `apps/api/import_flows.py` | 1 |
| API JSON | `apps/api/routes/imports.py`, `apps/api/routes/approvals.py` | 1 |
| Páginas web | `apps/web/views/imports.py`, `apps/web/views/approvals.py` | 1 |
| Contrato del run (parámetros, input del grafo, estado final) | `packages/platform/imports/` | 1 y 2 |
| Reglas de los CSV de entrada | `packages/csv_rules/` (también las usa el nodo `ValidateInputCSVs`) | 1 y 2 |
| Archivos de los runs | `packages/platform/artifacts.py` | 1 y 2 |
| Solicitudes HITL | `packages/platform/approvals/` | 1 y 2 |
| Checkpointer | `packages/platform/checkpoint/` | 1 (migración) y 2 |
| Ejecución de un tramo | `apps/worker/pipeline_runner.py` | 2 |
| Traducción del stream a eventos | `apps/worker/pipeline_events.py` | 2 |
| Tareas `bulk_import_start` / `bulk_import_resume` | `apps/worker/pipeline_tasks.py` (importa `packages/bulk_import`) | **solo 2** |
| Detección de runs huérfanos | `apps/worker/tasks.py::detect_orphan_runs` | 1 |

La imagen 1 nunca importa `packages/bulk_import` ni `pipeline_tasks.py`: lo verifica `tests/unit/platform/test_image_boundary.py`. La api encola las tareas del pipeline **por nombre** (`BULK_IMPORT_START_TASK`, `BULK_IMPORT_RESUME_TASK` en `packages/platform/queue.py`).

## 3. Lanzar una importación

**Formulario** (`/imports/new`, o `POST /api/imports` en multipart):

| Campo | Regla |
|---|---|
| `source_name` | Letras, números, `-` y `_`. Identifica el lote |
| `dspace_collection` | UUID de la colección destino |
| `input_source_type` | `csv` (exige `source_csv`) o `pdf_minio` (exige `minio_bucket`) |
| `repository_csv` | CSV exportado de SEDICI. **Obligatorio en cada run**: no siempre se deduplica contra todo el repositorio |
| `enrichment_enabled` | Completar metadatos con AIRA antes de deduplicar (ver «Enriquecimiento», abajo) |
| `umbral_seguro`, `umbral_revision` | Defaults 10 y 30; el seguro no puede superar al de revisión |
| bitstreams | Por defecto no se importan (`import_exclude_bitstreams = true`) |

**Validación antes de encolar.** Los CSV pasan por las mismas reglas que el nodo `ValidateInputCSVs` (`packages/csv_rules`): archivo legible en UTF-8, con encabezado y filas, columna de título o DOI en el de origen, y columnas de título e identificador SEDICI en la exportación. Si algo falla, el formulario muestra el error y no se crea el run. El nodo del pipeline sigue haciendo la validación completa (unicidad del identificador, columna sintética).

**Enriquecimiento.** Necesita AIRA (`PIPELINE_AIRA_API_URL`, por defecto `http://host.docker.internal:8020`).

- **Con DOI o ISBN**, se completan las celdas vacías de la fila. Un valor de la fuente nunca se reemplaza.
- **Sin DOI ni ISBN**, la fila no se enriquece.
- **Si después falta título, autor, fecha o tipo**, la fila va a revisión manual, con una obra parecida como sugerencia si AIRA la encuentra por título.
- **Si AIRA falla**, el run se pausa en la bandeja: reintentar, seguir sin enriquecer (o sin sugerencias) o cancelar. Al reintentar no se repiten las consultas ya respondidas.

**`pending_to_review.csv`** tiene las filas apartadas, con las columnas de la fuente, el motivo (`quarantine_reason`) y lo que encontró AIRA:

| Columnas | Qué son | Qué hacer |
|---|---|---|
| `enriquecido_<campo>` | Datos hallados por el DOI o el ISBN de la fila | Son confiables: copiarlos si faltan |
| `sugerencia_<campo>` | Una obra con un título parecido. **Puede ser otra**, aunque `sugerencia_estado` diga `matched` | Comprobarla en `sugerencia_url`. `sugerencia_evidencia` dice en qué se parece |
| `sugerencia_alternativas` | Hasta dos obras más | Comprobarlas si la primera no es |

Para volver a importar las filas corregidas: completar las columnas de la fuente y lanzar otra importación con ese archivo. Si la sugerencia es correcta y tiene DOI, alcanza con copiarlo a la columna de DOI e importar con el enriquecimiento activado. Las columnas de revisión se descartan solas al importar.

**`run.input`** guarda los parámetros y los nombres de los archivos, no rutas absolutas:

```json
{"params": {"source_name": "unlp_doaj", "input_source_type": "csv", "dspace_collection": "...", ...},
 "files": {"source_csv": "source.csv", "repository_csv": "sedici_export.csv"},
 "original_names": {"source_csv": "export_doaj.csv", "repository_csv": "sedici_2026.csv"}}
```

El worker arma el estado inicial del grafo con `build_graph_input()`: `workspace_dir` apunta a `work/` y las rutas de los artefactos (`dedup_output_csv_path`, `sedici_ready_csv_path`, `saf_output_path`, `import_mapfile_path`, `pending_to_review_csv_path`) a `artifacts/`. `SetupWorkspace` respeta las rutas que vienen en el input, así que `packages/bulk_import` no necesita saber nada de la plataforma.

## 4. Archivos de un run

```
/data/runs/{run_id}/
  inputs/      CSV subidos (origen, exportación de SEDICI, CSV corregidos de un HITL)
  work/        efímeros del pipeline (CSV genéricos, configs de crosswalk...)
  artifacts/   dedup.csv, pending_to_review.csv, sedici_ready.csv, saf_output/, mapfile.txt
```

- `/data` es un volumen que montan la api y los dos workers **en la misma ruta**: las rutas que el grafo guarda en su estado (y en el checkpoint) valen en todos los procesos.
- `work/` se borra cuando el run termina en `succeeded` o `cancelled`. Si falla, queda para depurar o retomar.
- Los **artefactos** se pueden descargar desde el detalle del run apenas existen, incluso durante una pausa: por ejemplo, revisar `sedici_ready.csv` antes de aprobar la importación. El SAF es un directorio; se comprime en `saf_output.zip` la primera vez que se pide.
- Todo el acceso pasa por `ArtifactStore`: pasar a S3 (fase 5) cambia esa clase, no a quienes la usan.

## 5. Estados de un run de importación

```mermaid
stateDiagram-v2
  [*] --> queued: POST /imports
  queued --> running: el worker toma el job
  running --> waiting_approval: el grafo se pausa en un HITL
  waiting_approval --> queued: alguien responde
  waiting_approval --> cancelled: «Cancelar importación»
  running --> succeeded: FinalizePipeline completed (o lote vacío)
  running --> cancelled: termination human_abort (rechazo en un HITL)
  running --> failed: termination fatal / excepción
  running --> interrupted: el worker murió (sin heartbeat)
  queued --> interrupted: el worker murió antes de empezar el tramo
  failed --> queued: «Retomar» (si resumable)
  interrupted --> queued: «Retomar»
```

| Fin del grafo | Estado del run | ¿Se puede retomar? |
|---|---|---|
| `pipeline_status = completed`, sin finalización | `succeeded` | — |
| Finalización `empty_batch`: la fuente no tenía registros, todos fueron a cuarentena o la deduplicación descartó los que quedaban | `succeeded` (resultado «nada para importar») | — |
| Finalización `human_abort` | `cancelled` | No |
| Finalización `fatal` o errores sin resolver | `failed` | No: el grafo llegó a `END` |
| Excepción en un nodo | `failed` | **Sí** |
| El worker murió | `interrupted` | **Sí** |

**Retomar un run cortado en `ImportToDspace` (N4).** No reenvía el lote. Antes de enviarlo, el nodo deja un registro en `work/` (`import_launch_<hash>.json`) y después le agrega el id del proceso de DSpace. Al retomar:

- **con el id del proceso:** espera ese mismo proceso e informa su resultado real;
- **sin el id** (el worker murió entre el envío y la respuesta): el run termina en `failed` con `IMPORT_OUTCOME_UNKNOWN`, y hay que verificar en DSpace si se crearon ítems;
- **sin registro** (el lote no se había enviado): lo envía normalmente.

`work/` se conserva mientras el run no termine en `succeeded` o `cancelled`. No hay que borrarlo a mano en un run que se vaya a retomar: sin el registro, el lote se enviaría de nuevo. Los runs que quedaron en `failed` por este motivo antes de la spec 020 siguen sin poder retomarse.

## 6. Eventos de un run

El worker recorre `graph.astream(..., stream_mode=["updates", "tasks"], subgraphs=True)` (`apps/worker/pipeline_runner.py`):

| Evento | Cuándo | Payload |
|---|---|---|
| `progress` | Termina un nodo | `node`, `phase`, `duration_ms`, `step`/`total` (posición en `PIPELINE_STEPS`, o `null` para nodos HITL y de ingesta), `node_error` = `{code, category, message}` del `ErrorContract` si el nodo lo dejó (los eventos anteriores a la spec 015 lo tienen como texto) |
| `recovery` | Una tarea dejó pasos de recuperación (`State.recovery_events`) | `node`, `phase`, `level` (0 reintento automático, 1 agente, 2 operador, 3 fatal o sin resolver), `outcome`, `code`, `count`, `attempts`, `duration_s`, `message`. Sin los `reported` (ya están en el `progress`), agrupados por nivel, resultado y code, sin repetir ids y con un máximo de 200 por tramo |
| `log` | Un logger de `packages/bulk_import`, `packages/clients` o `packages/transforms` emite `WARNING` o más | `level`, `logger`, `message` (máx. 200 por tramo) |
| `approval` | El grafo se pausó | `approval_id`, `kind`, `title` |
| `status`, `result`, `error` | Igual que en la fase 1 | — |

**Nunca** se guarda el estado del grafo en un evento: tiene rutas del servidor y, a veces, datos voluminosos. Los nodos que no están en `PIPELINE_STEPS` no mueven la barra de progreso.

Además, el worker guarda en `runs.current_node` el último nodo que empezó: la detección de huérfanos lo informa en el mensaje de error.

**Errores manejados por el `error_handler`.** Cuando un nodo lanza una excepción y su `error_handler` la traduce a un `ErrorContract`, LangGraph ejecuta el handler como otra tarea, `__error_handler__<nodo>`. El error y los pasos de recuperación vienen en esa tarea, no en la del nodo (que termina con `error`). `SegmentTracker` (`apps/worker/pipeline_events.py`) la informa como el fin de `<nodo>`: emite su `progress` con la duración desde que empezó el nodo y sus `recovery`. El runner solo persiste lo que el tracker devuelve.

## 7. Retomar y runs huérfanos

- **«Retomar»** (`POST /runs/{id}/resume`): vuelve a poner el run en cola y encola `bulk_import_resume` con `resume = None`. El grafo continúa desde el último checkpoint: solo se re-ejecuta el nodo que falló, no los HITL ya respondidos.
- **Runs huérfanos** (`detect_orphan_runs`, cada minuto en el worker liviano): si el worker-pipeline muere de golpe (OOMKilled, reinicio del contenedor) no puede marcar su propio run. El chequeo busca los jobs de la cola `bulk_import` en `doing` cuyo worker no manda heartbeat hace más de `APP_STALLED_WORKER_SECONDS` (60), marca el run como `interrupted` y cierra el job como fallido. El umbral es el mismo que usa Procrastinate para dar de baja workers (`worker_defaults`, ver [worker.md](worker.md) §5). Si el tramo seguía vivo, al terminar no pisa el estado: deja un aviso en la bitácora y «Retomar» continúa desde el checkpoint. También marca `interrupted` un run que quedó en `queued` porque el worker murió antes de empezar el tramo, salvo que ya tenga otro job en cola (ver [worker.md](worker.md), «Runs huérfanos»).
- **Acciones a la vez sobre el mismo run:** cancelar, responder un HITL y «Retomar» bloquean la fila del run (`SELECT ... FOR UPDATE`) antes de cambiar su estado. Si dos personas actúan a la vez, la segunda ve el estado que dejó la primera: por ejemplo, responder un HITL de un run que otra persona acaba de cancelar devuelve `409` y no encola la reanudación.
- En desarrollo, `watchfiles` reinicia el worker-pipeline al cambiar el código: un run en curso queda `interrupted` y se puede retomar.

La bandeja de revisiones (permisos, render de cada `HitlRequest`, validación de respuestas) está en [hitl.md](hitl.md).

## 8. Decisiones de diseño

Tomadas el 2026-12-01.

| # | Tema | Decisión |
|---|---|---|
| D1 | Ejecución del grafo | En proceso, dentro del worker. Sin LangGraph Server: agrandaría el stack (Redis + su propio Postgres) y tiene condiciones de licencia propias |
| D2 | Imágenes | Imagen 1 (sin `packages/bulk_import`): `api` y `worker` liviano (limpieza, retención, detección de runs huérfanos). Imagen 2: `worker-pipeline` (`apps`, `packages`, `agent_prompts`). Comparten PostgreSQL y el volumen `/data` |
| D3 | Checkpointer | `AsyncPostgresSaver` en el schema `langgraph`; tablas creadas por la migración `0004` fuera de transacción. `thread_id = str(run.id)`, sin FKs entre schemas |
| D4 | Pausas HITL | El job termina en cada pausa; reanudar es otro job |
| D5 | Registro de HITL | Tabla `approval_requests` |
| D6 | Permisos de HITL | Uno por tipo de HITL. Desde la spec 015: `hitl:validate_regex`, `hitl:error_review`, `hitl:approve_import` |
| D7 | Vista de HITL | `markdown-it-py` sin HTML, macro Jinja propia, validación en la api antes de reanudar |
| D8 | Archivos | `/data/shared/` (insumos, solo lectura), `{run}/work/` (efímeros), `{run}/inputs/` y `{run}/artifacts/` (persistentes, descargables) |
| D8.1 | Exportación de SEDICI | Se sube en cada run y se valida igual que el CSV de origen |
| D8.2 | Subidas | Límite `APP_MAX_UPLOAD_MB` (200), escritura por streaming |
| D9 | HITL con archivo | El operador adjunta el CSV; la api lo guarda en `inputs/` y responde con la ruta |
| D10 | Configuración | Sin URLs ni rutas fijas: variables de entorno o rutas relativas |
| D10.1 | Credenciales de DSpace | ~~Solo admin~~: reemplazada por N6 |
| D11 | Red y colas | Servicios por HTTP con URLs en `.env`; la api cambia de puerto; cola `bulk_import` con servicio `worker-pipeline` propio |
| D12 | Eventos | Progreso nodo por nodo; solo nodo, fase, duración, paso `n/16` y `node_errors`; logs `WARNING`+ a `run_events`; tipo de evento `approval`. Desde la spec 015, también `recovery` |
| D13 | Estados | Nuevo estado `cancelled`; solo se cancelan runs en pausa |
| D14 | Worker caído | Botón «Retomar» |
| D15 | Formulario | Tipo de fuente `csv` (archivo obligatorio) o `pdf_minio` (bucket obligatorio); umbrales con defaults; colección por UUID |
| D16 | Usuario en el grafo | Solo metadatos del run. Fase 4: `context_schema` con `CurrentUser` |
| D17 | Artefactos | Lista fija de descargables con sentido para el usuario |
| D18 | Retención | Pendiente: limpieza cada 90 días en el worker liviano |

### Decisiones sobre los hallazgos de los chequeos previos

| # | Tema | Decisión |
|---|---|---|
| N1 | Detección de pausas HITL | El worker toma los interrupts del stream, nunca del snapshot después de un error (ver la sección siguiente) |
| N2 | Validación de CSV en la api | Las reglas de `validate_input_csvs_node` pasan a un módulo compartido sin pandas, que usan el nodo y la api |
| N3 | Artefactos durante una pausa | Rutas de artefactos explícitas en el input del run. `curate_metadata_node` respeta `pending_to_review_csv_path` del estado (corregido) |
| N4 | Retomar dentro de `ImportToDspace` | Permitido desde la spec 020: el nodo no reenvía un lote ya enviado, espera el mismo proceso (ver la sección 5). Antes estaba bloqueado |
| N5 | Imagen del pipeline | torch para CPU y volumen para la caché de modelos de HuggingFace |
| N6 | `dspace_target_review` | **No** queda solo para admin: se resuelve con el permiso `hitl:dspace_target`, asignable a cualquier rol (reemplaza a D10.1). Desde la spec 015 la revisión del destino es un `error_review` y el permiso es `hitl:error_review` |
| N7 | Detalles | Api en el puerto `8010`; botón «Retomar» + detección de huérfanos con estado `interrupted`; `work/` se borra al cerrar el run en `succeeded`/`cancelled`, el resto de la limpieza queda para más adelante; los nodos fuera de `PIPELINE_STEPS` se informan sin `n/16` |
| N8 | Cuarentena de la ingesta de PDFs | La curación no borra la ruta configurada cuando no hay pendientes, y el sanitizer agrega sus filas al archivo en lugar de pisarlo |

## 9. Cómo detecta el worker que el grafo se pausó en un HITL

Esta sección explica una regla de implementación que no es obvia y que, si se rompe, genera solicitudes de aprobación fantasma.

### 1. Qué es una pausa

Un nodo HITL llama a `ask_human()`, que llama a `interrupt(payload)`. LangGraph detiene el grafo, guarda el estado en el checkpointer y devuelve el control a quien estaba ejecutando el grafo: en nuestro caso, la tarea `bulk_import_start` o `bulk_import_resume` del worker. Cada pausa tiene un **`interrupt_id`** único: es lo que después se usa para responder con `Command(resume={interrupt_id: respuesta})`.

El worker tiene que distinguir tres finales posibles de un tramo de ejecución:

| Final | Qué hace el worker |
|---|---|
| El grafo se pausó en un HITL | Crea la fila en `approval_requests`, pone el run en `waiting_approval` y termina el job |
| El grafo llegó a `END` | Cierra el run según `pipeline_status` y `termination` |
| Se lanzó una excepción | Marca el run `failed` (o `interrupted`, si el proceso murió) |

### 2. Dos maneras de enterarse de una pausa

**a) Durante el stream.** Mientras el worker recorre `graph.astream(..., stream_mode=["updates", "tasks"], subgraphs=True)`, cuando un nodo se pausa llega un chunk `updates` con la clave `__interrupt__`. Como los HITL viven dentro de subgrafos, el mismo interrupt llega **dos veces**, con el mismo `id`:

```
updates ns=('Phase2:99401687-...',)  __interrupt__ ids=['5eabcf77...']   ← desde el subgrafo
updates ns=()                         __interrupt__ ids=['5eabcf77...']   ← propagado al grafo raíz
```

`ns` es el *namespace*: la ruta de subgrafos desde la raíz. `()` es el grafo principal.

**b) Después, leyendo el snapshot.** `await graph.aget_state(config, subgraphs=True)` devuelve el último checkpoint, y su campo `interrupts` lista los interrupts que el checkpoint tiene registrados como pendientes.

### 3. Por qué el snapshot puede mentir después de un error

En el spike del 2026-12-01 se encadenaron estos jobs:

| Job | Qué pasó | `aget_state(...).interrupts` al final |
|---|---|---|
| 3 | El grafo se pausa en `approve_import` | `[approve_import]` ✔ correcto |
| 4 | Se responde `approve_import`; el nodo siguiente lanza una excepción (simula la caída del worker) | `[approve_import]` ✘ **ya estaba respondido** |
| 5 | Se retoma con `astream(None, config)` | `[]`, y el run termina sin volver a preguntar |

¿Por qué en el job 4 sigue apareciendo? El subgrafo guarda su avance en su propio checkpoint: ahí `ApproveImport` figura como terminado (por eso el job 5 no vuelve a preguntar). Pero el checkpoint del **grafo principal** no avanza: la tarea que ejecuta el subgrafo terminó con una excepción, así que el grafo principal sigue apuntando al checkpoint anterior. Ese checkpoint todavía tiene registrada la pausa original de su tarea. El snapshot la informa como pendiente aunque ya se haya respondido.

Si el worker decidiera «el grafo está esperando aprobación» mirando el snapshot después de una excepción, crearía una **solicitud fantasma**: el formulario mostraría una pregunta ya respondida, y responderla de nuevo no tendría efecto.

### 4. La regla

1. Durante el stream, juntar los interrupts de los chunks `__interrupt__` **solo del namespace raíz** (`ns == ()`). Así cada pausa se cuenta una sola vez.
2. Si el stream terminó **sin excepción** y se juntó al menos un interrupt → el run está en pausa: crear las `approval_requests` con esos `interrupt_id`.
3. Si el stream terminó sin excepción y sin interrupts → el grafo llegó a `END`.
4. Si hubo una excepción → no mirar `interrupts` del snapshot: el run falló, y «Retomar» continúa desde el último checkpoint.

```mermaid
flowchart TD
  S["astream del tramo"] --> E{"¿excepción?"}
  E -- sí --> F["run failed / interrupted<br/>no se leen interrupts del snapshot"]
  E -- no --> I{"¿llegó algún __interrupt__<br/>con ns = ()?"}
  I -- sí --> W["approval_requests por cada interrupt_id<br/>run waiting_approval<br/>el job termina"]
  I -- no --> D["el grafo llegó a END<br/>cerrar el run"]
```

### 5. Una respuesta inválida es una pausa nueva

Si el operador manda una respuesta que no respeta el contrato, `ask_human()` vuelve a llamar a `interrupt()` con el motivo en `feedback`. Para el worker es una pausa **nueva**, con **otro** `interrupt_id`: la solicitud anterior ya quedó marcada como `resolved` (con la respuesta rechazada), cualquier otra solicitud que siguiera `pending` en el run pasa a `superseded` y se crea una nueva solicitud `pending` con el `feedback`. Con la validación previa en la api (D7) esto debería ser raro, pero el grafo sigue siendo la red de seguridad.
