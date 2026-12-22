# Plan de la Fase 2: el pipeline de importación como run de la plataforma

> **Estado:** decisiones D1 a D18 tomadas el 2026-12-01 (ver §6). Hallazgos N1 a N8 de los chequeos previos resueltos (§7.3 y §7.4). **Pasos 1 a 10 implementados** en `feature/bulk-import-run`; la documentación vigente está en [importaciones.md](importaciones.md) y [hitl.md](hitl.md). Las secciones 3 a 5 conservan el análisis original de opciones.

## 1. Objetivo

Que un usuario con permiso pueda, desde la web:

1. Lanzar una importación masiva: subir los CSV o indicar el bucket de MinIO y elegir la colección destino.
2. Ver el avance en vivo, nodo por nodo, con el mismo SSE de la fase 1.
3. Resolver los HITL del pipeline desde una bandeja, con formularios generados desde `HitlRequest`.
4. Ver el resultado y descargar los artefactos: CSV de deduplicación, SAF y mapfile.

Y que todo eso sobreviva a reinicios: una pausa HITL de horas o días no ocupa un worker, y si el worker se cae, el run se puede retomar desde el último checkpoint.

**Fuera de alcance:** el agente y el chat (fase 4), la capa de dominio (fase 3) y S3 definitivo (fase 5, salvo que decidamos adelantarlo en la D8).

## 2. Punto de partida: lo que hoy condiciona el diseño

Relevado del código actual:

| # | Hallazgo | Dónde | Por qué importa |
|---|---|---|---|
| H1 | El grafo se arma con `create_graph(persistence_saver)` y acepta cualquier checkpointer | `core/graph.py:220` | El worker puede compilarlo con `AsyncPostgresSaver` sin tocar `core` |
| H2 | Hay **4 HITL**, todos con el contrato `HitlRequest` / `HitlResponse`: `validate_regex`, `dedup_error_review`, `dspace_target_review`, `approve_import` | `core/utils/hitl.py` y nodos | Una sola vista genérica alcanza para los cuatro |
| H3 | `ask_human` vuelve a preguntar (nuevo `interrupt()`) si la respuesta es inválida, con el motivo en `feedback` | `core/utils/hitl.py:190` | Una respuesta mal formada genera una nueva pregunta, no un error |
| H4 | `SetupWorkspace` respeta `state["workspace_dir"]` si viene en el input; si no, usa `runs/` relativo al cwd | `core/nodes/setup_node.py` | La plataforma puede fijar el workspace por run **sin tocar `core`** |
| H5 | El HITL `dedup_error_review` pide `csv_path`: una **ruta del servidor** | `core/agent/dedup_recovery/agent.py:231` | En la web, el operador no conoce rutas del servidor: necesita subir un archivo |
| H6 | El HITL `dspace_target_review` dice «corregí DSPACE_EMAIL/DSPACE_PASSWORD en el .env y reintentá», y las credenciales se leen del `.env` en cada llamada | `dspace_target_node.py`, `dspace_import_client.py:102` | En la web, un catalogador no puede editar el `.env` del servidor |
| H7 | `read_dspace_credentials` reemplaza `host.docker.internal` por `localhost` | `dspace_import_client.py:119` | **Dentro de un contenedor eso rompe la conexión a DSpace**: `localhost` es el propio worker |
| H8 | MinIO está fijo en `localhost:9003` | `core/nodes/ingest_nodes.py:86` | Mismo problema dentro de un contenedor |
| H9 | El deduplicador se llama por `CROSSWALK_API_URL`, por defecto `localhost:8000`, y su compose publica el **puerto 8000 del host** | `core/clients/base_client.py`, `Modulo-Nacho/Backend/docker-compose.yml` | **Choca con la api de la plataforma (puerto 8000).** Con `make up` y `make platform-up` juntos, uno de los dos no levanta |
| H10 | `WORKSPACE_PATH` tiene por defecto un path absoluto de tu máquina | `core/utils/config.py:62` | Dentro del contenedor no existe |
| H11 | La memoria episódica (Chroma) persiste en `data/episodic_memory/chroma_db` dentro del repo | `core/memory/episodic_memory/store.py:29` | En Docker necesita un volumen o se pierde en cada rebuild |
| H12 | `core` importa código de `mcps.dspace_mcp` | `dspace_import_client.py:190` | La imagen del worker tiene que incluir `mcps/` |
| H13 | `requirements.txt` trae `sentence-transformers` (torch), Chroma, PyMuPDF, tesseract… El `.venv` pesa 5,8 GB | `requirements.txt` | La imagen del worker va a ser muy pesada; la de la api no lo necesita |
| H14 | Los nodos son síncronos (`def`) | `core/nodes/*` | Con `astream`, LangGraph los corre en un thread pool: el event loop del worker sigue libre |

H7 a H10 obligan a **tocar `core`** en esta fase, aunque sea poco. Es la primera vez que la plataforma lo necesita; cada cambio se propone antes por separado (D10).

## 3. Arquitectura propuesta (sujeta a las decisiones)

```mermaid
sequenceDiagram
  participant U as Navegador
  participant A as api
  participant PG as PostgreSQL
  participant W as worker-pipeline
  participant G as Grafo (core)
  U->>A: POST /imports (CSV + parámetros)
  A->>A: guarda archivos en el workspace del run
  A->>PG: runs(kind=bulk_import, queued) + job bulk_import_start
  W->>PG: toma el job (lock run:{id})
  W->>G: astream(input, thread_id=run_id) con AsyncPostgresSaver
  G-->>W: nodo terminado → run_events (progress)
  G-->>W: interrupt(HitlRequest)
  W->>PG: approval_requests(pending) + run waiting_approval
  Note over W: el job TERMINA; el worker queda libre
  U->>A: bandeja → formulario → POST respuesta
  A->>PG: approval resolved + job bulk_import_resume
  W->>G: astream(Command(resume=...), thread_id)
  G-->>W: ... → FinalizePipeline
  W->>PG: run succeeded / failed + result
```

## 4. Decisiones

### D1. Cómo ejecuta el worker el grafo

| Opción | Cómo | A favor | En contra |
|---|---|---|---|
| **A. En proceso** | El worker importa `core.graph.create_graph(saver)` y llama `astream` | Control total: checkpointer propio, eventos, locks, permisos. Sin servicios extra | El worker carga todas las dependencias del pipeline (D2) |
| B. LangGraph Server | El worker o la api hablan por HTTP (`langgraph-sdk`) con un servidor de LangGraph que corre el grafo | Studio ve los threads de la plataforma; la API de threads/runs/interrupts ya viene hecha | `langgraph dev` es en memoria y solo para desarrollo. El servidor productivo autohospedado agrega Redis y su propio Postgres, y tiene condiciones de licencia propias. Dos fuentes de verdad para el estado de un run |

**Propuesta: A.** Es lo que asumen `backend.md` y la fase 1 (Procrastinate + `run_events`). `make up` y `langgraph dev` siguen existiendo para desarrollar y depurar el grafo en Studio, independientes de la plataforma.

### D2. Imagen y dependencias del worker

Hoy hay una sola imagen (`.[platform]`) para `api`, `worker` y `migrate`. El pipeline necesita además `requirements.txt` (H13) y `mcps/` (H12).

| Opción | A favor | En contra |
|---|---|---|
| A. Una sola imagen con todo | Simple: un build | La api y `migrate` cargan varios GB que no usan; builds lentos para cualquier cambio |
| **B. Un Dockerfile con dos *targets*** (`platform` liviano y `pipeline` = `platform` + `requirements.txt` + `mcps/`) | La api sigue liviana; la capa pesada se cachea y solo se reconstruye si cambia `requirements.txt` | Dos imágenes que mantener (mismo Dockerfile) |
| C. Worker del pipeline fuera de Docker (en el `.venv` del host) | Arranque inmediato, sin imagen pesada; red igual que `make up` | Rompe «todo en Docker Compose» que elegimos en la fase 1; no es reproducible |

**Propuesta: B**, con dos servicios de worker (ver D11): `worker` (liviano, tareas de plataforma) y `worker-pipeline` (imagen pesada, cola `bulk_import`).

Subdecisión: ¿pasar las dependencias del pipeline de `requirements.txt` a un extra `pipeline` de `pyproject.toml` ahora, o dejar `requirements.txt` hasta la fase 5? **Propuesta:** dejarlo; el Dockerfile instala `requirements.txt` en ese target.

### D3. Checkpointer en PostgreSQL

Usar `AsyncPostgresSaver` (`langgraph-checkpoint-postgres`) en el schema `langgraph` que ya reservamos.

**D3.1. Quién crea sus tablas.** `saver.setup()` aplica sus propias migraciones (tablas `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`).

| Opción | A favor | En contra |
|---|---|---|
| A. `setup()` al arrancar el worker-pipeline | Es lo que documenta LangGraph; las actualizaciones de la librería se aplican solas | El schema cambia fuera de Alembic; dos workers arrancando a la vez corren `setup()` en paralelo (es idempotente, pero conviene un advisory lock) |
| **B. Una migración Alembic que llama a `setup()`** (como hicimos con Procrastinate) | Un único punto de migración (`make platform-migrate`); el worker no necesita permisos de DDL | Al actualizar `langgraph-checkpoint-postgres` hay que acordarse de agregar una migración. Alembic necesitaría la librería instalada en la imagen liviana (es chica, sin torch) |

**Propuesta: B.**

**D3.2. Schema.** El saver no tiene parámetro de schema: se fija con `options=-c search_path=langgraph` en su pool de conexiones, igual que hicimos con Procrastinate. Sin decisión pendiente.

**D3.3. `thread_id`.** **Propuesta:** `thread_id = str(run_id)`: un run, un thread. Ya existe la columna `runs.thread_id`.

### D4. Qué pasa con el job cuando el grafo se pausa en un HITL

| Opción | Cómo | A favor | En contra |
|---|---|---|---|
| **A. El job termina en cada pausa** | Al detectar el `interrupt`, el worker registra la solicitud, pone el run en `waiting_approval` y termina. Resolver encola `bulk_import_resume` | El worker queda libre durante horas/días. Un reinicio no pierde nada: el estado está en el checkpoint | Un run son varios jobs; hay que encadenarlos bien (lock por run) |
| B. El job espera la respuesta | El job queda vivo escuchando `LISTEN` hasta que alguien responda | Un solo job por run, código lineal | Ocupa un slot del worker mientras espera; un reinicio mata la espera. Con concurrencia 1 (D11), un HITL pendiente bloquea todas las importaciones |

**Propuesta: A.** Es el diseño de `backend.md` §3.

### D5. Cómo se registran los HITL pendientes

| Opción | A favor | En contra |
|---|---|---|
| **A. Tabla `approval_requests`** (`run_id`, `interrupt_id`, `kind`, `node`, `payload` = `HitlRequest`, `required_permission`, `status`, `response`, `resolved_by`, `resolved_at`) | Bandeja con una consulta (pendientes que mi permiso puede resolver). Queda registro de quién resolvió qué. Resolver una sola vez es un `UPDATE ... WHERE status='pending'` atómico | Duplica en la tabla lo que ya está en el checkpoint |
| B. Leer los interrupts del checkpoint (`aget_state`) en cada pantalla | Una sola fuente de verdad | La bandeja tendría que abrir el checkpoint de cada run en pausa; no hay dónde guardar quién resolvió; el `api` necesitaría el grafo compilado (y las dependencias pesadas) para leerlo |
| C. Solo eventos en `run_events` | Nada nuevo | Sin estado consultable (pendiente / resuelta); difícil de filtrar por permiso |

**Propuesta: A.** El checkpoint sigue siendo la verdad para *reanudar*; la tabla es la verdad para *quién puede responder y quién respondió*.

Estados de una solicitud: `pending` → `resolved`, o `cancelled` si el run se cancela, o `superseded` si una respuesta inválida generó una nueva pregunta (H3).

### D6. Permisos de los HITL

**D6.1. Granularidad.**

| Opción | Ejemplo | A favor | En contra |
|---|---|---|---|
| A. Uno genérico | `hitl:resolve` | Simple | No se puede separar «revisar regex» de «aprobar la importación» |
| **B. Uno por tipo de HITL** | `hitl:validate_regex`, `hitl:dedup_review`, `hitl:dspace_target`, `hitl:approve_import` | Cada rol recibe exactamente lo que le toca | Cuatro permisos más en el catálogo |
| C. Por nivel de riesgo | `hitl:review` (regex, dedup, destino), `hitl:approve_import` | Término medio | Agrupa decisiones que quizás quieras separar después |

**Propuesta: B.**

**D6.2. Dónde vive el mapeo `kind` → permiso.**

| Opción | A favor | En contra |
|---|---|---|
| **A. En la plataforma** (un dict en `packages/platform`) | `core` no cambia; el pipeline no sabe de usuarios | Un `kind` nuevo sin mapear tiene que fallar de forma visible (propuesta: queda pendiente con el permiso de admin y se registra un warning) |
| B. Campo `required_permission` en `HitlRequest` | El nodo declara qué permiso pide | Cambia el contrato de `core` y lo ata a la plataforma |

**Propuesta: A.**

**D6.3. ¿Quién puede responder?** Opciones: (a) cualquiera con el permiso del HITL; (b) además, solo si puede ver el run (el creador o quien tenga `runs:view_all`); (c) separación de funciones: quien lanzó el run **no** puede aprobar `approve_import`. **Propuesta: (b)**, y (c) como opción que podemos activar más adelante. Esto define si un catalogador puede autoaprobar su propia importación: es una decisión institucional, no técnica.

### D7. Cómo se dibuja un `HitlRequest` en Jinja

**D7.1. Bloques de evidencia.** Un parcial por tipo (`text`, `key_value`, `table`, `code`, `diff`). Sin decisión salvo el markdown de `TextBlock` y `summary`:

| Opción | A favor | En contra |
|---|---|---|
| A. Mostrarlo como texto preformateado | Cero dependencias | Se ven los `**` y listas crudos |
| **B. `markdown-it-py` con HTML deshabilitado** | Buen render; con HTML desactivado no hay XSS | Una dependencia más (chica) |

**Propuesta: B.**

**D7.2. Formularios desde `fields_schema` (JSON Schema).**

| Opción | A favor | En contra |
|---|---|---|
| **A. Macro Jinja propia que soporta el subconjunto que usamos** (string, `format: uuid`, enteros, booleanos, enum) + un test que recorre todos los HITL y falla si aparece un tipo no soportado | Pequeño, controlado, sin JS | Hay que extenderlo cuando un HITL use un tipo nuevo |
| B. Librería JS de formularios JSON Schema (isla) | Soporta todo | Rompe «Jinja primero» para algo que hoy son 3 campos simples |

**Propuesta: A.** Hoy los campos son: `regex` (string), `collection` (UUID) y `csv_path` (string, ver D9).

**D7.3. Validación de la respuesta.**

| Opción | A favor | En contra |
|---|---|---|
| A. Solo en el grafo (`ask_human` re-pregunta con `feedback`) | Una sola implementación | Un error de tipeo cuesta un job entero: reanudar, cargar checkpoint, re-preguntar |
| **B. En la api con `jsonschema` contra `fields_schema`, y el grafo como red de seguridad** | Error inmediato en el formulario | Dependencia `jsonschema`; la validación pydantic del nodo puede ser más estricta que el schema (por eso el grafo sigue validando) |

**Propuesta: B.**

### D8. Dónde viven los archivos (inputs, workspace y artefactos)

El pipeline escribe muchos archivos intermedios y guarda **sus rutas** en el estado. Tras una pausa, el run puede reanudarse en otro contenedor: los archivos tienen que seguir ahí.

| Opción | Cómo | A favor | En contra |
|---|---|---|---|
| A. Volumen Docker compartido | `/data/runs/{run_id}` montado en `api` y `worker-pipeline`; `workspace_dir` se pasa en el input (H4) | Trivial; `core` no cambia; las rutas del estado siguen valiendo al reanudar | Solo sirve en un host (o con un volumen de red) |
| B. S3 ya (SeaweedFS o el MinIO actual) | La api sube a S3; el worker baja a un dir temporal al empezar cada job y sube todo al terminar o pausar | Es el destino final (`datos.md`); habilita varios hosts | Sincronizar un workspace completo en cada pausa; rutas locales en el checkpoint que dejan de existir; bastante código para algo que todavía no necesitamos |
| **C. A + interfaz `ArtifactStore`** | Hoy implementación de disco sobre el volumen; la api solo usa la interfaz (guardar input, listar y descargar artefactos) | Simple hoy, y el cambio a S3 en la fase 5 queda acotado a una clase | Hay que respetar la interfaz desde el principio |

**Propuesta: C.**

**D8.1. El CSV exportado de SEDICI (`repository_csv_path`).** Es grande y es el mismo para muchas importaciones.

| Opción | A favor | En contra |
|---|---|---|
| A. Subirlo en cada run | Nada nuevo que modelar | Lento y repetitivo; cada run puede usar una versión distinta sin que se note |
| B. «Exportaciones de SEDICI» administradas: un admin sube la exportación una vez y cada run elige una (por defecto, la más reciente) | Rápido de lanzar; queda registrado contra qué exportación se deduplicó | Una pantalla y una tabla más |
| C. Que el worker la descargue de DSpace | Siempre actualizada | Fuera de alcance: exportar SEDICI entero es un proceso aparte |

**Propuesta: B**, con A como alternativa mínima si querés recortar alcance.

**D8.2. Límite de tamaño de subida.** Propuesta: configurable (`APP_MAX_UPLOAD_MB`, 200 por defecto), escritura por streaming a disco (sin cargar el archivo en memoria).

### D9. El HITL que pide una ruta de archivo (H5)

`dedup_error_review` → opción `provide_manual_csv` pide `csv_path`.

| Opción | A favor | En contra |
|---|---|---|
| A. Mostrar el campo como texto | Nada que hacer | Inusable en la web |
| B. La plataforma reconoce el campo por su nombre (`csv_path`), muestra un `<input type=file>`, guarda el archivo en el workspace del run y responde con esa ruta | `core` no cambia | Acoplamiento por nombre de campo: frágil |
| **C. Marcar el campo en `core` como archivo** (`json_schema_extra={"format": "file-path"}`) y que la macro de formularios lo trate como subida | Explícito, reutilizable por cualquier HITL futuro | Cambio chico en `core` (una línea) |

**Propuesta: C.**

### D10. Cambios mínimos en `core` (H6 a H11)

Cada uno es independiente; se proponen como commits separados y ninguno cambia el comportamiento con `make up`.

| Cambio | Opciones | Propuesta |
|---|---|---|
| **H7** `host.docker.internal` → `localhost` | (a) quitar el reemplazo y que `.env` diga `localhost` para uso en el host; (b) hacerlo condicional a una variable | (a): el reemplazo existe porque el `.env` lo comparte un contenedor (MCP) y el host; con la variable correcta en cada entorno no hace falta |
| **H8** MinIO fijo | Leer `MINIO_ENDPOINT` (default `localhost:9003`) | Sí |
| **H10** `WORKSPACE_PATH` | Default relativo al repo (`Path(__file__).parents[2]`) en vez de tu path absoluto | Sí |
| **H11** Chroma | Variable `EPISODIC_MEMORY_DIR` con el default actual, y un volumen en el compose | Sí |
| **H6** credenciales de DSpace | Ver D10.1 | — |

**D10.1. Credenciales de DSpace en la plataforma (H6).**

| Opción | A favor | En contra |
|---|---|---|
| **A. Cuenta de servicio en el entorno del worker**; el HITL sigue igual y «Reintentar» lo usa un admin después de corregir la configuración | `core` no cambia; ninguna contraseña viaja por la web ni queda en el checkpoint | El catalogador ve un mensaje que habla del `.env` (texto confuso) |
| B. Igual que A, pero cambiando el texto de la opción a algo neutro («Reintentar después de que un administrador corrija las credenciales») | Mensaje correcto para la web | Cambio de texto en `core` |
| C. Credenciales por usuario cargadas en la plataforma | Cada importación queda a nombre de quien la hizo en DSpace | Guardar contraseñas de terceros cifradas: alcance grande; nunca en el estado del grafo |

**Propuesta: B.**

### D11. Red, puertos y colas en Docker

**D11.1. Cómo llega el worker a DSpace, al deduplicador, al extractor y a MinIO** (los levanta `make up`, con sus propios compose y redes).

| Opción | A favor | En contra |
|---|---|---|
| **A. Por el host:** `extra_hosts: host.docker.internal:host-gateway` y las URLs apuntan a los puertos publicados | Funciona igual sin importar cómo se llamen las redes de los otros repos | Depende de que los servicios publiquen puertos en el host (hoy lo hacen) |
| B. Unir el worker a las redes externas de cada compose | Tráfico interno, sin pasar por el host | Acopla nuestro compose a nombres de redes de repos hermanos que pueden cambiar |

**Propuesta: A.** Las URLs del worker van en un `.env.pipeline` (o en el compose) distinto del `.env` que usa `langgraph dev` en el host.

**D11.2. Choque de puertos (H9).** El deduplicador publica el 8000 del host y la api de la plataforma también. Opciones: (a) mover la api de la plataforma a otro puerto (p. ej. 8010); (b) cambiar el puerto del deduplicador en su repo. **Propuesta: (a)**, porque el otro repo no es nuestro. Implica actualizar `APP_ALLOWED_ORIGIN`, la doc y los tests de integración.

**D11.3. Cola y concurrencia.**

| Opción | A favor | En contra |
|---|---|---|
| A. Misma cola `runs` y mismo worker | Nada nuevo | Una importación de horas compite con todo lo demás; necesitaría la imagen pesada |
| **B. Cola `bulk_import` con su propio servicio `worker-pipeline` (concurrencia 1 al inicio)** | Aísla la carga pesada; la concurrencia se ajusta según los límites de los LLM y del deduplicador | Un servicio más en el compose |

**Propuesta: B.** Con D4-A, la concurrencia 1 no bloquea por HITL pendientes: solo corre un tramo de pipeline a la vez.

### D12. Qué eventos emite un run de importación

**D12.1. Modo de streaming de LangGraph.**

| Modo | Qué da | Uso |
|---|---|---|
| `updates` + `subgraphs=True` | Cada nodo terminado (incluso dentro de subgrafos) y su salida | Progreso nodo por nodo |
| `tasks` | Inicio y fin de cada tarea | Mostrar «ejecutando X» antes de que termine |
| `custom` | Lo que el nodo escriba con `get_stream_writer()` | Progreso dentro de un nodo largo (p. ej. «50/300 ítems»). **Requiere cambiar nodos de `core`** |
| `messages` | Tokens de los LLM | Demasiado ruido para esta vista |

**Propuesta:** `updates` + `tasks` con `subgraphs=True` en esta fase; `custom` queda para cuando un nodo concreto lo necesite.

**D12.2. Qué se guarda en cada evento.** El estado del pipeline tiene rutas y a veces datos voluminosos. **Propuesta:** guardar solo nombre del nodo, fase, duración, paso `n/16` (desde `PIPELINE_STEPS`) y, si existe, el `node_errors` de ese nodo. **Nunca** el estado completo.

**D12.3. Logs de Python de `core`.** Opciones: (a) no llevarlos a la web (quedan en `docker logs`); (b) un `logging.Handler` que copia `WARNING` o más a `run_events` del run en curso; (c) todos los niveles. **Propuesta: (b).**

**D12.4. Tipos de evento.** Opciones: reutilizar `log` para avisar de un HITL, o agregar el tipo `approval` (`{approval_id, kind, title}`) para que la página del run muestre un enlace al formulario. **Propuesta:** agregar `approval`.

### D13. Estados de un run de importación

El pipeline termina con `pipeline_status` (`completed`/`failed`) y, si corresponde, una `termination` (`fatal`, `human_abort`, `empty_batch`).

| Fin del pipeline | Opción A: estados actuales | Opción B: agregar `cancelled` |
|---|---|---|
| `completed` | `succeeded` | `succeeded` |
| `empty_batch` | `succeeded` + resultado «nada para importar» | `succeeded` + resultado |
| `human_abort` | `failed` con el motivo | **`cancelled`** |
| `fatal` / excepción | `failed` | `failed` |

**Propuesta: B.** «El operador decidió no importar» no es una falla, y la lista de runs se lee mejor.

**D13.1. Cancelar desde la web.** Opciones: (a) solo cancelar runs en `waiting_approval` (marca las solicitudes como `cancelled` y el run como `cancelled`, sin tocar el worker); (b) también cancelar runs en `running` (Procrastinate permite pedir la cancelación de un job en curso; hay que verificar el mecanismo exacto en 3.11 y qué pasa con un nodo síncrono a mitad de camino). **Propuesta: (a)** en esta fase.

### D14. Recuperación si el worker muere

Hoy (fase 1) un run queda en `running` para siempre. Con checkpoints se puede retomar.

| Opción | A favor | En contra |
|---|---|---|
| **A. Botón «Retomar»** en runs en `running` sin job activo: encola `bulk_import_resume` con `Command` vacío, que continúa desde el último checkpoint | Explícito; el operador ve qué pasó | Manual |
| B. Reintento automático de Procrastinate (`retry=`) | Sin intervención | Reintenta también errores que no son de infraestructura; un nodo con efectos externos (importar a DSpace) podría repetirse |
| C. A + detectar jobs colgados (workers sin heartbeat) y marcar el run como `interrupted` | El run no miente sobre su estado | Un estado y una tarea periódica más |

**Propuesta: A** en esta fase, **C** si da el tiempo. Ojo con B: `ImportToDspace` no es idempotente.

### D15. Formulario de lanzamiento

Campos posibles: `source_name`, tipo de fuente (`csv` / `pdf_minio`), CSV de origen o bucket + prefijo, exportación de SEDICI (D8.1), `dspace_collection`, `enrichment_enabled`, umbrales de dedup (`umbral_seguro`, `umbral_revision`), `import_exclude_bitstreams`.

Preguntas:
- ¿Exponemos `pdf_minio` en esta fase o solo `csv`? (El ingest de PDFs depende además del extractor de metadatos.)
- ¿Los umbrales van en un bloque «Avanzado» o se fijan con los defaults?
- ¿La colección se escribe como UUID o se elige de una lista que la api trae de DSpace? (La lista es más cómoda pero acopla la api a DSpace.) **Propuesta:** UUID en esta fase; el nodo `ValidateDspaceTarget` ya la valida.

Validación previa en la api: **Propuesta:** chequeos baratos (extensión, tamaño, que el CSV tenga encabezado y la columna de título) para dar error inmediato; el `validation_node` del grafo sigue siendo la validación autoritativa.

### D16. Usuario dentro del grafo

| Opción | A favor | En contra |
|---|---|---|
| **A. Solo metadatos** (`config["metadata"] = {"run_id", "user_id"}`) | `core` no cambia; LangSmith muestra quién lanzó cada traza | Los nodos no pueden decidir según el usuario (hoy no lo necesitan) |
| B. `context_schema` de LangGraph con `CurrentUser` | Lo que van a necesitar las tools del agente (fase 4) | Cambia `core` sin un uso concreto todavía |

**Propuesta: A**, y B en la fase 4.

### D17. Artefactos descargables

Opciones: (a) ninguno en esta fase; (b) lista fija: CSV de dedup, CSV listo para SEDICI, ZIP del SAF y mapfile; (c) explorador de todo el workspace. **Propuesta: (b)**, con permiso «puede ver el run» y servidos por la api desde el `ArtifactStore` (D8).

### D18. Retención

Checkpoints, `run_events` y workspaces crecen sin límite. **Propuesta:** documentar el problema y no implementar limpieza en esta fase. Alternativa: un comando `make platform-prune DAYS=90` para runs terminados.

## 5. Pasos de implementación (orden tentativo)

Una rama `feature/bulk-import-run` desde `develop`, con un commit (o pocos) por paso. Los pasos 1 a 3 no cambian nada visible.

| Paso | Contenido | Depende de |
|---|---|---|
| 1 | **Cambios mínimos en `core`** (D10): MinIO, `WORKSPACE_PATH`, Chroma, `host.docker.internal`, campo de archivo (D9), texto del HITL de DSpace. Tests unitarios existentes en verde | D9, D10 |
| 2 | **Infraestructura:** target `pipeline` en el Dockerfile, servicio `worker-pipeline`, volumen `/data`, `extra_hosts`, puerto de la api (D11.2), `.env` del pipeline | D2, D8, D11 |
| 3 | **Checkpointer:** dependencia `langgraph-checkpoint-postgres`, migración `0004` (schema `langgraph` + `setup()`), helper que compila el grafo una vez por proceso con el saver | D3 |
| 4 | **Modelo de datos:** `approval_requests`, `sedici_exports` (si D8.1-B), estado `cancelled`, tipo de evento `approval`, permisos nuevos (`workflow:bulk_import.run`, `hitl:*`) con su migración de seed | D5, D6, D8.1, D12.4, D13 |
| 5 | **`ArtifactStore`** de disco y subida por streaming | D8 |
| 6 | **Tareas:** `bulk_import_start` y `bulk_import_resume` (contrato de tareas de la fase 1), traducción de `astream` a `run_events`, detección de interrupts → `approval_requests`, cierre del run según `pipeline_status` / `termination` | D1, D4, D12, D13 |
| 7 | **API JSON:** `POST /api/imports`, `GET /api/approvals`, `GET /api/approvals/{id}`, `POST /api/approvals/{id}/resolve`, `POST /api/runs/{id}/cancel`, `POST /api/runs/{id}/resume`, descarga de artefactos | D6, D7.3, D13.1, D14, D17 |
| 8 | **Web:** formulario de importación, bandeja HITL, vista genérica de `HitlRequest` (bloques + macro de formularios), detalle del run con el paso actual y enlace al HITL pendiente, descargas | D7, D15 |
| 9 | **Tests:** unitarios (mapeo de eventos con un grafo falso, macro de formularios contra los 4 HITL reales, permisos de la bandeja, `ArtifactStore`); integración de la plataforma con un **grafo de prueba con un `interrupt()`** (sin LLM ni DSpace); E2E con el pipeline real solo si lo pedís | — |
| 10 | **Documentación:** `docs/platform/importaciones.md` (flujo completo, tareas, estados), `hitl.md` (bandeja, render, permisos), actualización de `worker.md`, `runs-y-eventos.md`, `desarrollo.md`; ADR 0005 (ejecución del grafo en el worker y HITL por jobs) | — |

## 6. Decisiones tomadas

Acordadas el 2026-12-01. El registro corto queda también en [importaciones.md](importaciones.md).

| # | Decisión |
|---|---|
| D1 | El grafo corre **en proceso** dentro del worker. Se descarta LangGraph Server: agranda el stack (Redis + su propio Postgres) y tiene condiciones de licencia propias |
| D2 | **Dos imágenes.** Imagen 1 (`apps/`, `packages/platform`, nunca `core`): `api` + `worker` liviano (limpieza, retención y detección de runs huérfanos). Imagen 2: `worker-pipeline` (`apps/`, `packages/platform`, `core/`, `mcps/`). Compartido: PostgreSQL (datos y cola) y el volumen `/data`. A futuro, la imagen 1 suma las librerías de LangGraph para el agente (fase 4) |
| D3 | `AsyncPostgresSaver` en el schema `langgraph`. Tablas creadas por la migración Alembic `0004`: primero el schema y después `PostgresSaver(conn).setup()` **fuera de transacción** (conexión dedicada con `autocommit=True`, `row_factory=dict_row`, `options=-c search_path=langgraph`), porque `setup()` usa `CREATE INDEX CONCURRENTLY`. `langgraph-checkpoint-postgres` y `psycopg-pool` van en las dependencias de la plataforma. En runtime, `worker-pipeline` usa su propio `AsyncConnectionPool` chico (`max_size=4`). Sin FKs entre schemas; el vínculo es `thread_id = str(run.id)` en `app.runs.thread_id` |
| D4 | El job **termina en cada pausa**; reanudar es otro job |
| D5 | Tabla `approval_requests` (`run_id`, `interrupt_id`, `kind`, `node`, `payload`, `required_permission`, `status`, `response`, `resolved_by`, `resolved_at`) |
| D6 | **Un permiso por tipo de HITL** |
| D7 | `markdown-it-py` con HTML deshabilitado; macro Jinja propia para los formularios; validación en la api antes de encolar la reanudación |
| D8 | Tres zonas: insumos compartidos (`/data/shared/...`, solo lectura), efímeros (`{run}/work/`, se borran al pasar a `succeeded` o `cancelled`, y tras N días si `failed`), entradas y artefactos (`{run}/inputs/`, `{run}/artifacts/`, descargables y con retención larga) |
| D8.1 | El CSV exportado de SEDICI **se sube en cada run** (no siempre se deduplica contra todo el repositorio) y pasa por las mismas validaciones que el CSV de origen |
| D8.2 | Límite de subida configurable (`APP_MAX_UPLOAD_MB`, 200), escritura por streaming |
| D9 | El operador adjunta el CSV en el formulario; la api lo guarda en `inputs/` y responde al HITL con esa ruta. **Verificado:** el contrato lo soporta sin cambios (ver §7) |
| D10 | **Ninguna URL ni ruta fija**: todo por variables de entorno o rutas relativas |
| D10.1 | ~~`dspace_target_review` lo resuelve solo un admin~~. Reemplazada por N6: se resuelve con el permiso `hitl:dspace_target`, asignable a cualquier rol |
| D11.1 | Los servicios (APIs y MCPs) se acceden por HTTP con URLs definidas en `.env`, sin unirse a redes internas de Docker |
| D11.2 | La api de la plataforma se muda de puerto |
| D11.3 | Cola `bulk_import` con su propio servicio `worker-pipeline` |
| D12 | Progreso nodo por nodo (`updates` + `tasks`, `subgraphs=True`). Cada evento guarda solo nodo, fase, duración, paso `n/16` y el `node_errors` del nodo. Los logs `WARNING`+ de `core` van a `run_events`. Nuevo tipo de evento `approval` |
| D13 | Nuevo estado `cancelled`; solo se cancelan runs en `waiting_approval` |
| D14 | Botón «Retomar» |
| D15 | Select de tipo de fuente: `csv` exige el archivo adjunto; `pdf_minio` exige el bucket. Umbrales con sus defaults. Colección por UUID |
| D16 | Usuario solo como metadatos del run. **Fase 4:** pasar a `context_schema` con `CurrentUser` |
| D17 | Lista fija de artefactos descargables: solo lo que tiene sentido para el usuario |
| D18 | Retención: **más adelante**, el worker liviano limpia cada 90 días |

## 7. Resultados de los chequeos previos

Hechos el 2026-12-01 con un spike descartable contra el Postgres de la plataforma (schema temporal, borrado al terminar) y `langgraph==1.2.24` + `langgraph-checkpoint-postgres==3.2.1`, usando el contrato real de `core/utils/hitl.py`.

### 7.1. Confirmado

| Chequeo | Resultado |
|---|---|
| `setup()` dentro de una transacción | Falla: `ActiveSqlTransaction: CREATE INDEX CONCURRENTLY cannot run inside a transaction block`. Con conexión en autocommit y `search_path=langgraph` crea `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` y `checkpoint_migrations`. Confirma el diseño de D3 |
| Dependencias de `langgraph-checkpoint-postgres` | `langgraph-checkpoint`, `orjson`, `psycopg`, `psycopg-pool`. Trae `langchain-core` a la imagen 1, pero **no** `langgraph` ni torch. Se instala sin conflictos nuevos en el `.venv` |
| Interrupt dentro de un subgrafo | El stream lo emite dos veces: en el namespace del subgrafo y en el raíz (`ns=()`), con el mismo `id`. `aget_state(config, subgraphs=True).interrupts` lo devuelve con su `id` y el payload de `HitlRequest` |
| Reanudar desde otro proceso | Cada job con su propio pool, saver y grafo compilado: `Command(resume={interrupt_id: respuesta})` reanuda bien. El nodo HITL se re-ejecuta entero (esperado, por eso están separados) |
| Respuesta inválida (H3) | `ask_human` re-pregunta con un **`interrupt_id` nuevo** y el motivo en `feedback`. La solicitud anterior pasa a `superseded` y se crea otra |
| Normalización de la respuesta | Un UUID en mayúsculas llega al estado en su forma canónica (lo hace `validate_response`) |
| Retomar tras una caída | Un nodo que lanza una excepción deja el run en el último checkpoint; `astream(None, config)` re-ejecuta **solo ese nodo**, no los HITL ya respondidos |
| Serialización | Estado con `AIMessage`, dicts anidados y `None`: ida y vuelta sin warnings del serializador. 12 checkpoints ocupan ~13 kB (el estado guarda rutas, no datos) |
| Campo de archivo en el contrato (D9) | `json_schema_extra={"format": "file-path"}` aparece en `fields_schema` como `"format": "file-path"`. `jsonschema` (ya instalado) valida `minLength` y `format: uuid` con `FormatChecker` |
| Jobs colgados (D14-C) | Procrastinate 3.11 tiene `job_manager.get_stalled_jobs(seconds_since_heartbeat=...)` y tareas periódicas (`@app.periodic`): la detección de huérfanos en el worker liviano no necesita nada extra |

### 7.2. Hallazgos que requieren una decisión

**N1. Interrupts: tomarlos del stream, no de `aget_state` después de un error.** Tras la caída simulada, `aget_state(...).interrupts` **seguía mostrando el `approve_import` ya respondido**. Si el worker decidiera «está esperando aprobación» leyendo el snapshot después de una excepción, crearía una solicitud fantasma. Propuesta: el worker toma los interrupts de los chunks `__interrupt__` del namespace raíz (`ns=()`) durante el stream, y solo si el stream terminó sin excepción. No hace falta decidir nada más; lo dejo registrado porque cambia la implementación del paso 6.

**N2. Validar el CSV en la api sin `core` (choca D2 con D7/D8.1).** La validación que corre el pipeline sobre los CSV de entrada es `validate_input_csvs_node` (`core/nodes/validation_node.py`, nodo `ValidateInputCSVs`), no `validate_csv_structure`: esa última es el guardrail de la recuperación de dedup y compara un CSV modificado contra su original. `validate_input_csvs_node` vive en `core` y usa pandas, y la imagen 1 no lleva `core`.

| Opción | A favor | En contra |
|---|---|---|
| A. Mover las reglas puras (candidatos de título/ID, chequeos de archivo) a un módulo compartido (p. ej. `packages/csv_rules`) que usan el nodo y la api | Una sola definición; error inmediato en el formulario | Toca `core` (el nodo importa del módulo nuevo); la imagen 1 necesita pandas o reescribir las reglas con el módulo `csv` |
| B. La api hace chequeos baratos con `csv` de la stdlib (encabezado legible, columna de título) y el nodo sigue siendo la validación completa | `core` no cambia; imagen 1 liviana | Las reglas quedan duplicadas en parte; un CSV puede pasar el formulario y fallar en el primer nodo |
| C. La api encola un job de validación en `worker-pipeline` y el formulario espera el resultado | Validación idéntica, sin duplicar | Respuesta lenta (cola, arranque del job); complica el formulario |

Propuesta: **A**, con las reglas reescritas sobre `csv` de la stdlib para no meter pandas en la imagen 1.

**N3. Dónde escriben los nodos: `work/` vs `artifacts/`.** `SetupWorkspace` respeta las rutas que vienen en el input, así que la plataforma puede pasar `workspace_dir={run}/work` y rutas explícitas para `dedup_output_csv_path`, `sedici_ready_csv_path`, `saf_output_path`, `import_mapfile_path` y `pending_to_review_csv_path` apuntando a `artifacts/`, **sin tocar `core`**. Excepción: `curation_nodes.py:555` (ingesta de PDFs) escribe `pending_to_review.csv` directo en `workspace_dir` sin mirar el estado.

| Opción | A favor | En contra |
|---|---|---|
| A. Rutas explícitas en el input + un cambio de una línea en `curation_nodes` para respetar `state["pending_to_review_csv_path"]` | Los artefactos están en `artifacts/` desde que se generan: se pueden descargar **durante una pausa** (p. ej. revisar `sedici_ready.csv` antes de aprobar la importación) | Un cambio chico en `core` |
| B. Todo en `work/` y una «promoción» que copia los artefactos a `artifacts/` al terminar | `core` no cambia | Durante una pausa HITL no hay nada descargable; si el run falla antes de la promoción, se pierden |

Propuesta: **A**. Además, el SAF es un **directorio**: el ZIP hoy solo existe en memoria al subirlo a DSpace. Para descargarlo, el `ArtifactStore` lo comprime al pedirlo (o el worker lo comprime al generarlo).

**N4. `ImportToDspace` no es seguro de retomar.** El nodo lanza el proceso en DSpace y hace polling dentro del mismo nodo; el `processId` no queda en el estado. Si el worker muere durante el polling, «Retomar» re-ejecuta el nodo y **lanza una segunda importación** (ítems duplicados en SEDICI).

| Opción | A favor | En contra |
|---|---|---|
| A. La plataforma bloquea «Retomar» si el run cayó dentro de `ImportToDspace` y lo marca `failed` con un mensaje claro («verificar en DSpace antes de reintentar») | `core` no cambia | Requiere intervención manual en DSpace |
| B. Partir el nodo en `LaunchImport` (guarda `processId` en el estado) + `WaitImport` (polling); retomar solo repite el polling | Retomar es seguro | Cambio de estructura en `core` (nodos nuevos, `PIPELINE_STEPS`, tests) |

Propuesta: **A** en esta fase, **B** anotado para más adelante.

**N5. Peso de la imagen 2 y modelo de embeddings.** torch está instalado con CUDA: `nvidia/` ocupa 2,7 GB y `torch/` 1,1 GB. Lo usa solo la memoria episódica (Chroma + `SentenceTransformerEmbeddingFunction` con `all-MiniLM-L6-v2`), que además **descarga el modelo de HuggingFace la primera vez que se usa**.

| Opción | A favor | En contra |
|---|---|---|
| A. torch CPU (`--index-url https://download.pytorch.org/whl/cpu`) + volumen para la caché de HuggingFace (`HF_HOME`) | Imagen varios GB más chica; el modelo se descarga una vez | El target `pipeline` instala torch por separado antes de `requirements.txt` |
| B. Imagen con CUDA tal cual | Sin trabajo extra | Imagen de ~5 GB para un modelo de embeddings chico, sin GPU en el servidor |

Propuesta: **A**. La memoria episódica también necesita su volumen (`EPISODIC_MEMORY_DIR`, H11).

**N6. «Solo un admin resuelve `dspace_target_review`» (D10.1) sale gratis con D6.** Basta con que el permiso `hitl:dspace_target` solo lo tenga el rol `admin`. Consecuencia: la opción «Usar otra colección» de ese mismo HITL también queda solo para admin. Si querés que un catalogador pueda cambiar la colección pero no reintentar credenciales, haría falta permiso por opción (más complejo; lo postergaría).

**N7. Detalles menores a confirmar.**
- **Puerto de la api (D11.2):** propongo `8010`.
- **D14 vs D2:** en D14 elegiste el botón «Retomar» y en D2 describiste la detección de huérfanos por heartbeat en el worker liviano (D14-C). Asumo **las dos**: el worker liviano marca el run como `interrupted` y el botón lo retoma. Eso suma el estado `interrupted`.
- **Limpieza de `work/`:** al pasar a `succeeded` o `cancelled` la hace el mismo `worker-pipeline` al cerrar el run (ahora). La de runs `failed` tras N días, sesiones e invitaciones vencidas queda para más adelante en el worker liviano (D18).
- **Pasos sin número:** los nodos HITL y los de ingesta no están en `PIPELINE_STEPS`; sus eventos se registran sin `n/16`.

### 7.3. Decisiones sobre los hallazgos

Acordadas el 2026-12-01. La explicación didáctica de N1 está en [importaciones.md](importaciones.md#cómo-detecta-el-worker-que-el-grafo-se-pausó-en-un-hitl).

| # | Decisión |
|---|---|
| N1 | Interrupts tomados del stream (namespace raíz), nunca del snapshot tras un error |
| N2 | Las reglas de `validate_input_csvs_node` pasan a un módulo compartido sin pandas, usado por el nodo y la api |
| N3 | Rutas de artefactos explícitas en el input. **Hecho:** `curate_metadata_node` respeta `pending_to_review_csv_path` del estado (`core/nodes/curation_nodes.py`, con test) |
| N4 | «Retomar» bloqueado si el run cayó en `ImportToDspace`; partir el nodo, más adelante |
| N5 | torch para CPU + volumen para la caché de HuggingFace |
| N6 | `dspace_target_review` **no** es solo para admin: permiso `hitl:dspace_target` asignable a cualquier rol. Reemplaza a D10.1 |
| N7 | Puerto `8010`; «Retomar» + detección de huérfanos (estado `interrupted`); limpieza de `work/` al cerrar el run, el resto más adelante; nodos fuera de `PIPELINE_STEPS` sin `n/16` |

### 7.4. Hallazgo N8 (resuelto: opción a)

**N8. La cuarentena de la ingesta de PDFs puede perderse o terminar en `work/`.** Al corregir N3 aparecieron dos comportamientos previos de `core`, solo en runs `pdf_minio`:

1. Si la curación no deja pendientes, `curate_metadata_node` devuelve `pending_to_review_csv_path: None`. Eso **borra del estado** la ruta que puso la plataforma, y si después `PreDedupSanitizer` pone ítems en cuarentena, los escribe en `work/pending_to_review.csv` (su ruta por defecto), no en `artifacts/`.
2. Si la curación sí deja pendientes, `PreDedupSanitizer` escribe en el **mismo archivo** con `to_csv` y **pisa** los pendientes de la curación.

Opciones: (a) que la curación no devuelva la clave cuando no hay pendientes, y que el sanitizer agregue filas al archivo si ya existe; (b) dos archivos distintos (`pending_curation.csv` y `pending_sanitizer.csv`), ambos artefactos; (c) dejarlo para cuando se revise la ingesta de PDFs. **Decisión (2026-12-01): opción (a).** Hecho en el paso 1: `CurateMetadata` omite la clave cuando no hay pendientes y `PreDedupSanitizer` agrega sus filas al archivo existente (sin duplicar filas idénticas si se re-ejecuta).
