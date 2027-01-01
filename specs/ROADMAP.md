# Roadmap de specs de la plataforma

Índice de las specs de la aplicación web (plataforma + agente). Cada fila es una carpeta
`specs/NNN-*`. Las specs **as-built** documentan lo implementado antes de adoptar Spec Kit
(`spec.md` + `plan.md`, sin `tasks.md`); las demás siguen el ciclo completo
(specify → clarify → plan → tasks → analyze → implement).

Capa: **B** backend, **F** frontend (vistas Jinja/HTMX), **B+F** ambas.

**Ramas:** la fase 2 se cerró en `feature/platform-base` (PR #61). Desde la fase 3, una rama
por fase desde `develop` (la F3 va en `feature/f3-service-packages`), con commits atómicos (cada uno deja los tests en verde y se revisa por separado).

## Implementadas (as-built)

| # | Spec | Fase | Capa |
|---|---|---|---|
| 001 | [Base de la plataforma](001-platform-foundation/spec.md) | F1 | B |
| 002 | [Login local y sesiones](002-local-login-sessions/spec.md) | F1 | B+F |
| 003 | [Alta por invitación y administración de usuarios](003-user-invitations-admin/spec.md) | F1 | B+F |
| 004 | [Permisos y roles (RBAC)](004-rbac-permissions/spec.md) | F1–F2 | B |
| 005 | [Auditoría](005-audit-log/spec.md) | F1–F2 | B+F |
| 006 | [Runs con progreso en vivo](006-runs-live-events/spec.md) | F1 | B+F |
| 007 | [Interfaz web base](007-web-shell/spec.md) | F1 | F |
| 008 | [Worker del pipeline con checkpoints persistentes](008-pipeline-worker/spec.md) | F2 | B |
| 009 | [Lanzar una importación masiva desde la web](009-bulk-import-launch/spec.md) | F2 | B+F |
| 010 | [Progreso de la importación nodo por nodo](010-import-progress-events/spec.md) | F2 | B+F |
| 011 | [Bandeja de revisiones humanas (HITL)](011-hitl-inbox/spec.md) | F2 | B+F |
| 012 | [Cancelar, retomar y recuperar importaciones](012-run-lifecycle-control/spec.md) | F2 | B+F |
| 013 | [Descarga de artefactos de una importación](013-run-artifacts/spec.md) | F2 | B+F |
| 014 | [Pipeline configurable por entorno](014-core-env-decoupling/spec.md) | F2 | B |

## F2: cierre (rama `feature/platform-base`)

**Objetivo:** que la plataforma quede alineada con lo que `develop` cambió en el pipeline
(contrato de errores) antes del PR de la rama.

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 015 | Plataforma alineada con el contrato de errores | B+F | 011, 014 | Permiso para el HITL genérico `error_review` (saca de xfail `test_every_hitl_kind_in_core_has_a_permission`); textos de HITL sin "editá el .env"; `.env.pipeline.example` completo y sin `EPISODIC_MEMORY_DIR`; mostrar en el run el resumen del lote, los eventos de recuperación y las métricas por lote que agregó `develop` |

**Criterio de cierre:** tests unitarios en verde sin xfail de la plataforma y un run real de
punta a punta resuelto desde la bandeja.

## F3: servicios desacoplados y reorganización del monorepo (una sola rama)

**Objetivo:** la lógica que habla con servicios externos y la que transforma datos quedan en
paquetes propios, sin depender de LangGraph, del `State` ni de la plataforma. Los nodos, el
MCP de DSpace y la app pasan a ser adaptadores. Incluye lo que antes era la fase 5 (renombre de
`core` y reubicación de los MCP), para mover cada archivo una sola vez.

**Decisiones:**

- Primero el renombre mecánico (016) y después las extracciones, directo a su lugar final.
- `packages/clients` (I/O con servicios) y `packages/transforms` (lógica local, testeable offline).
- Las funciones de estos paquetes lanzan excepciones con significado de negocio
  (`ServiceUnavailable`, `AuthRejected`, `RequestRejected`, `ImportOutcomeUnknown`…). Cada
  adaptador las traduce a su idioma: el nodo a `ErrorContract`, la tool MCP a un error para el
  LLM, la app a estado del run o código HTTP. El catálogo de errores sigue siendo del grafo.
- Solo queda `dspace_mcp` en este repo. El resto de los MCP vive en los repos de cada servicio.
- El generador de SAF oficial es el nuestro (`packages/transforms/saf.py`).

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 016 | [Renombre de `core` a `packages/bulk_import`](016-bulk-import-package-rename/spec.md) ✅ | B | 015 | Commit mecánico: imports, `patch("core.…")`, `langgraph.json`, imágenes Docker y docs. Sin cambios de comportamiento. Se eliminó `graph_plan.py` |
| 017 | [Base de los paquetes de servicios](017-service-packages-base/spec.md) ✅ | B | 016 | Esqueleto de `packages/clients` y `packages/transforms`; jerarquía de excepciones que conserva la marca de transitoria para la `RetryPolicy`; clasificadores por tipo de excepción; test que exige un código del catálogo para cada excepción pública |
| 018 | [Clientes de crosswalk y deduplicación](018-backend-tool-clients/spec.md) | B | 017 | Cliente JWT base, `JobRecordStore`, `CrosswalkRunner` y `DeduplicatorClient` en `packages/clients`. La interpretación de los códigos HTTP del servicio sale de los clasificadores del grafo |
| 019 | [Enriquecimiento con AIRA](019-aira-enrichment/spec.md) ✅ | B | 017 | Los enriquecedores propios se reemplazan por AIRA: cliente y orquestación en `packages/clients`, `EnrichMetadata` y la tool del curador como adaptadores. Solo lo hallado por DOI o ISBN completa metadatos; lo hallado por título es una sugerencia en `pending_to_review.csv`. Si AIRA falla, el run se pausa en la bandeja: reintentar, seguir sin enriquecer o cancelar. Los campos nuevos (idioma, editorial, volumen, páginas, resumen) van en un commit aparte |
| 020 | [Importación y validación en DSpace](020-dspace-import-client/spec.md) | B | 017 | Cliente DSpace en `packages/clients` con las reglas de idempotencia de la importación adentro (registro de envío, «falló» vs. «resultado desconocido», mapfile). El MCP pasa a consumir el cliente y el pipeline deja de depender de `mcps/`. «Retomar» queda permitido durante la importación sin partir `ImportToDspace` (N4) |
| 021 | [Transformaciones locales](021-local-transforms/spec.md) | B | 017 | SAF, separación de autores y temas y correctores de metadatos en `packages/transforms` (`DataFrameEnricher` se eliminó en la 019). El CSV se lee como texto hasta el paquete, y un lote sin ítems nuevos finaliza con `empty_batch` |
| 022 | Extracción de PDFs | B | 018 | Listado y descarga de MinIO y llamada al extractor fuera de `pdf_ingest_node` |
| 023 | Limpieza y reubicación | B | 018–022 | `mcps/dspace_mcp` → `services/mcps/dspace_mcp`; `minio_mcp` (es el servidor de MinIO, no un MCP) → `services/minio`; eliminar `deduplicator_mcp`, `crossref_mcp`, `openalex_mcp`, `springer_mcp` y `core/agent/*` salvo el curador; quitar `langgraph_supervisor`, el checkpointer SQLite y las dependencias que quedaron sin uso al eliminar la memoria episódica (Chroma, `sentence-transformers`, torch) |

**Criterio de cierre:** los nodos no tienen lógica propia más allá de leer el estado, llamar a
los paquetes y traducir errores; `packages/clients` y `packages/transforms` no importan
LangGraph; tests unitarios en verde.

## F4: agente conversacional

**Objetivo:** una sección de chat donde el usuario ejecuta servicios por MCP y lanza
importaciones de punta a punta. **Prioridad del MVP:** que funcionen las llamadas aisladas a cada
servicio. La composición entre tools (por ejemplo, enriquecer un registro y después
deduplicarlo) queda para el final de la fase (035).

**MCP que usa el agente:** `dspace_mcp` (este repo), el del deduplicador (dedup y crosswalk,
`Modulo-Nacho/Backend/mcp`), el de AIRA (enriquecimiento) y los de `extraccion_metadatos`
(extracción). Los externos se mejoran en sus repos sin acoplarlos a este proyecto (ver
«Trabajo en repos hermanos»).

**Decisiones:**

- **Turno de chat como run** en un worker de agente (cola `agent`, imagen 1 más las librerías de
  LangGraph). Los eventos van a `run_events` (los tokens del LLM, agrupados) y se siguen con el
  SSE de F1. Una pausa para aprobar una tool termina el job, igual que un HITL del pipeline.
- **Supervisor con subagentes por dominio.** Hay unas 70 tools en total; el registro las deja
  deshabilitadas por defecto y se habilita un subconjunto curado. La selección dinámica
  (`LLMToolSelectorMiddleware`) queda para la 035.
- **Permisos de tools:** cada tool del registro tiene un permiso de grupo (`tool:dspace.read`,
  `tool:dspace.write`, `tool:dedup.run`, `tool:metadata.enrich`, `tool:metadata.extract`…) y un
  nivel de riesgo (`read`, `write`, `destructive`).
- **Credenciales de DSpace por usuario:** cada usuario de la plataforma tiene asociada su propia
  cuenta de DSpace. Nunca viajan en el `State`, en los argumentos de una tool, en el checkpoint ni
  en las trazas. Mientras no existan (hasta la 029), se usa la cuenta del `.env`. La importación
  masiva del pipeline sigue con la cuenta de servicio; si pasa a la cuenta del usuario se analiza
  más adelante.
- **Aprobación de tools riesgosas solo desde la bandeja** (la misma de la importación masiva).
  Aprobar desde una tarjeta en el chat queda para después del MVP (046).
- **Interfaz:** Jinja + HTMX + SSE, con eventos en formato AG-UI.
- **Archivos:** entrada por referencia (URL temporal firmada); salida por un endpoint de descarga
  del MCP, a reevaluar en la 030 si resulta complejo.
- **Tests de contrato:** dentro de cada spec, para el MCP que esa spec incorpora.

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 024 | `dspace_mcp` sobre Streamable HTTP | B | 023 | Migrar de SSE a Streamable HTTP; credenciales por request (encabezado) en lugar del cliente único armado con el `.env`; token de servicio entre la plataforma y el MCP; tests de contrato |
| 025 | Conversaciones y turnos del agente | B | 006, 008 | Conversaciones y threads; checkpointer en el schema `langgraph`; `CurrentUser` por `context_schema` (D16); turno como run en la cola `agent`; tokens agrupados en `run_events` |
| 026 | Interfaz de chat | F | 025 | Lista de conversaciones y vista de chat con streaming SSE; burbuja en texto mientras se genera y markdown renderizado al terminar |
| 027 | Registro de tools y permisos | B+F | 024 | Descubrir las tools de cada MCP y reconciliarlas con el registro (permiso de grupo + riesgo, deshabilitadas por defecto); capas 1 y 2 (visibilidad y ejecución); UI de admin |
| 028 | Supervisor y subagente DSpace de solo lectura | B | 025–027 | Supervisor con `create_agent` y un subagente con un subconjunto curado de tools de lectura de DSpace. **Hito: primera demo (024–028)** |
| 029 | Credenciales de DSpace por usuario | B+F | 024, 028 | Formulario en «Mi cuenta» que valida contra DSpace; guardado cifrado; el worker las inyecta en el encabezado de cada llamada al MCP. **A decidir:** guardar la contraseña cifrada o un token de máquina de DSpace (verificar que la versión de SEDICI lo soporte). El pipeline sigue con la cuenta de servicio |
| 030 | Archivos de la conversación | B+F | 013, 025 | Adjuntar archivos en el chat; entrada a los MCP por URL temporal firmada con límite de tamaño; salida por el endpoint de descarga de cada MCP |
| 031 | Subagente de metadatos | B | 028, 030 | Llamadas aisladas a AIRA (sugerir identificadores, enriquecer, localizar el PDF) y a la extracción; tests de contrato |
| 032 | Subagente de deduplicación y crosswalk | B | 028, 030 | Llamadas aisladas al MCP del deduplicador; tests de contrato |
| 033 | Tools de escritura con aprobación | B+F | 011, 029 | Capa 3: `HumanInTheLoopMiddleware` → `approval_requests` → resolución desde la bandeja, con el contrato `HitlRequest` (`kind="tool_approval"`) para reutilizar la macro de formularios; el chat muestra un enlace a la solicitud pendiente; una tool de escritura por turno (sin llamadas en paralelo) |
| 034 | Importaciones desde el chat | B | 009, 028 | Tools `start_bulk_import` y `get_import_status`, reutilizando el servicio de lanzamiento de la 009; enlace al run en el chat |
| 035 | Composición entre tools y selección dinámica | B | 031, 032 | Tools de adaptación (registros → CSV, exportar una colección para deduplicar contra ella) para encadenar servicios; `LLMToolSelectorMiddleware` si el subconjunto curado se queda corto |

**Criterio de cierre:** un usuario consulta DSpace, enriquece, extrae, deduplica y lanza una
importación desde el chat, cada acción con sus permisos, y las de escritura con aprobación.

## Ops (se revisa cerca del despliegue)

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 036 | Almacenamiento S3 | B | 013 | `ArtifactStore` sobre S3 (SeaweedFS o Garage) |
| 037 | Observabilidad | B | — | OpenTelemetry → Phoenix, logs estructurados con `run_id` y `user_id` |
| 038 | Evals en CI | B | 037 | Datasets locales versionados y resultados en Phoenix |
| 039 | Despliegue on-prem | B | 036 | Caddy con TLS, compose de producción, backups probados, secretos, CI de imágenes |
| 040 | Memoria de largo plazo por usuario | B | 025 | `PostgresStore` + pgvector |

## Después del MVP

Mejoras que no bloquean el MVP. Se retoman cuando F4 esté funcionando.

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 041 | Administración de roles y permisos | B+F | 004 | Pantalla de `admin:roles.manage`: crear roles, editar sus permisos, proteger los de sistema |
| 042 | Endurecimiento de la autenticación | B+F | 002, 003 | Ver y revocar sesiones activas, throttle compartido en Postgres, reseteo de contraseña asistido |
| 043 | Retención y limpieza | B | 006, 008, 013 | Tarea periódica del worker liviano: `run_events`, checkpoints y archivos de runs viejos (D18). Al borrar el `work/` de un run, MUST quitarle «Retomar»: ahí está el registro que evita importar el lote dos veces (020) |
| 044 | Monitor de runs | B+F | 006, 015 | Filtros, paginación y búsqueda de runs; métricas de errores por lote |
| 045 | Revisión de metadatos y SAF antes de aprobar | B+F | 011, 013 | Vista previa navegable del CSV listo y del SAF dentro de `approve_import` |
| 046 | Aprobación de tools desde el chat | B+F | 033 | Tarjeta de aprobación dentro de la conversación (mismo endpoint que la bandeja): `write` lo aprueba el dueño desde el chat, `destructive` sigue en la bandeja; cancelar la solicitud si el usuario escribe otro mensaje |
| 049 | Rechazos de datos del deduplicador sin depender del texto | B | 018 | `DataRejected` saca el archivo, la fila y el campo del mensaje del backend con expresiones regulares (`parse_dedup_rejection`): si el servicio cambia una palabra, esos campos dejan de mostrarse sin que nada falle. Analizar ese acoplamiento y plantear un enfoque más robusto, por ejemplo un cuerpo de error estructurado acordado con `Modulo-Nacho/Backend` (código, archivo, fila, campo), un test de contrato contra el backend real, o, como mínimo, un aviso cuando un `400` no se puede interpretar |
| 050 | Resolución de las filas apartadas | B+F | 011, 019 | Pantalla para resolver `pending_to_review.csv`: ver el motivo, lo confirmado (`enriquecido_*`) y lo sugerido (`sugerencia_*`), aceptar o corregir, y relanzar solo esas filas sin rehacer el CSV a mano (issue #29). Después, con lotes reales medidos, evaluar un agente revisor para los candidatos dudosos (issue #62) |
| 051 | Reintento programado ante errores de DSpace ajenos al lote | B+F | 012, 020 | Evaluar que «Reintentar más tarde» acepte un lapso de N minutos y el run se retome solo, y que los errores que no dependen del lote (DSpace caído, credenciales inválidas, login fallido antes de importar) no obliguen a correr de nuevo todo el pipeline. Requiere revisar D7 de H6 (credenciales fatales). Una importación con resultado desconocido queda afuera: nunca se reintenta sola (issue [#63](https://github.com/santiFie/sedici-agent-orchestrator/issues/63)) |
| 052 | Mensajes de error sin el cuerpo completo de la respuesta | B | 018, 020 | `error_for_response` agrega al mensaje la respuesta HTTP entera: si un proxy devuelve una página HTML, el operador la ve completa en el run. Dejar en el mensaje un texto corto y el cuerpo solo en `detail`, que ya se sanea y se trunca. Afecta a crosswalk, el deduplicador y DSpace |
| 053 | Sugerencias por título para las filas que aparta el curador | B | 019 | Hoy el curador de PDFs busca en AIRA por título solo si el modelo sigue el prompt, y a veces no lo hace: la fila llega a revisión sin pista. Pasa a hacerlo el código al terminar la curación, para las filas que van a revisión con un título legible, y el resultado queda en las columnas `sugerencia_*` de `pending_to_review.csv` en lugar de `correction_notes`. Se quita `by_title` de la tool y del prompt. Nunca completa metadatos. A definir: si AIRA no responde, dejar la fila sin sugerencia y con un aviso, sin pausar el run |

**Decisiones de F2 postergadas, sin spec todavía:** cancelar runs en `running` (D13.1-b);
separación de funciones, es decir, que quien lanza un run no pueda aprobarlo (D6.3-c); permisos
por opción dentro de un HITL (N6). **De F4:** si la importación masiva pasa a usar la cuenta de
DSpace de quien lanza el run.

## Condicionales

| # | Spec | Capa | Depende de | Alcance |
|---|---|---|---|---|
| 047 | Isla React para HITL complejos o el chat | F | 011, 026 | Solo si una revisión o el chat no se pueden resolver bien con Jinja + HTMX (requiere ADR) |
| 048 | Login con IdP institucional (OIDC/LDAP) | B+F | 002 | Solo si la institución ofrece un IdP |

## Trabajo en repos hermanos

No son specs de este repo, pero F4 depende de ellos. Cada mejora tiene que servir a cualquier
cliente, no solo a esta plataforma.

| Repo | Estado | Pendiente |
|---|---|---|
| `Modulo-Nacho/Backend` (`mcp/`) | Streamable HTTP, tools de dedup y crosswalk | Aceptar archivos por URL además de rutas locales; endpoint de descarga de resultados; límite de tamaño configurable |
| `AIRA` (rama `feature/mcp`) | Streamable HTTP, tools de enriquecimiento y localización de PDFs | Integrar la rama en `development` (hoy está 2 commits adelante y 17 atrás) |
| `extraccion_metadatos` | `feature/mcp_server` ya está integrada en `develop` | Aceptar archivos por URL; pasar a httpx async y lectura en streaming (hoy lee el archivo entero en memoria, con timeout de 120 s) |

## Descartadas

- **MCP propio de dominio** (antes 028): lo reemplazan los MCP de AIRA, `extraccion_metadatos`
  y el deduplicador, más `dspace_mcp`.
- **Fase 5 como fase aparte** (antes 034–035): absorbida por la F3 (016 y 023).

## Orden sugerido

1. **015** en `feature/platform-base`, y PR de la rama.
2. **F3 (016–023)** en una rama nueva: 016 → 017 → 018–022 (en cualquier orden, salvo que 022
   va después de 018) → 023.
3. **F4 (024–035):** primero el esqueleto vertical hasta la demo (024 → 025 → 026 y 027 → 028);
   después 029–034, y la composición (035) al final. El trabajo en los repos hermanos tiene que
   estar antes de 030–032.
4. **Ops (036–040)**, en el orden que pida el despliegue.
5. **Después del MVP (041–046 y 049–053)** y **condicionales (047–048)**.
