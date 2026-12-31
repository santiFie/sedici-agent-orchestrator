# Constitución de Módulo Marta (Bulk Importation Workflow)

## Core Principles

### I. Aprobación humana antes de cambiar código (NO NEGOCIABLE)

- Ningún agente MUST modificar código sin antes proponer el cambio y recibir la aprobación
  explícita del usuario. Esto incluye la fase `/speckit-implement`: las tareas se ejecutan
  solo después de que el usuario aprobó `spec.md`, `plan.md` y `tasks.md`.
- Al corregir errores o refactorizar, la propuesta MUST explicar la causa raíz y el
  funcionamiento interno del código afectado antes de mostrar el cambio.
- Commits y push MUST hacerse solo cuando el usuario los pide.

**Rationale:** es un proyecto de tesis; el autor tiene que poder defender cada decisión, y un
cambio no revisado en un pipeline que escribe en un repositorio institucional es caro de revertir.

### II. Pipeline como grafo modular con estado único

- El pipeline MUST mantenerse como un grafo de LangGraph de subgrafos secuenciales (Ingest →
  CrosswalkDedup, con Enrichment adentro → Export).
- La estructura de `packages/bulk_import/` y de sus subgrafos MUST NOT cambiar, salvo dentro de
  una spec de fase aprobada que lo declare en su alcance (F3: servicios desacoplados en
  `packages/clients` y `packages/transforms`, nodos como adaptadores y reorganización del
  monorepo). Fuera de esas specs, los cambios en `packages/bulk_import/` se limitan a lo que una
  spec necesite para integrarse con la plataforma, sin reestructurar.
- La lógica MUST vivir en `packages/bulk_import/nodes/` (o en la capa de dominio, cuando exista); los archivos
  de `packages/bulk_import/subgraphs/` solo cablean nodos y routing.
- Todos los grafos MUST compartir el `State` de `packages/bulk_import/state.py`. Los nodos MUST devolver dicts
  parciales con paths a artefactos (CSV/JSON) del workspace, no DataFrames ni objetos grandes.
- Agregar, renombrar o reordenar un nodo MUST actualizar en el mismo cambio `PIPELINE_STEPS` y
  `_NODE_FUNCTIONS` de `packages/bulk_import/graph.py`, y el conteo de pasos que muestra la plataforma.

**Rationale:** un estado único y nodos sin lógica de cableado mantienen el grafo legible,
testeable paso a paso (`run_pipeline_until_step`) y serializable por el checkpointer. Limitar la
reestructuración a specs de fase evita refactors oportunistas sin plan.

### III. Contrato de errores explícito

- Todo error funcional MUST reportarse con el `ErrorContract` (`packages/bulk_import/errors/`), con un `code` del
  catálogo central y una categoría (`transient`, `agent_recoverable`, `human_recoverable`,
  `fatal`, `unresolved`), en `state["node_errors"][<nodo>]` y `pipeline_status`.
- Lo inesperado MUST NOT capturarse genéricamente: un `except Exception` que oculta un bug está
  prohibido. Las degradaciones (ítems omitidos, enriquecimientos fallidos, cuarentenas) MUST
  quedar visibles en el estado y en las métricas de errores.
- Reintentos y timeouts MUST usar las primitivas de LangGraph (`RetryPolicy`, `TimeoutPolicy`,
  `error_handler`) en lugar de routers o bucles propios.
- Las operaciones no idempotentes contra servicios externos (p. ej. la importación en DSpace)
  MUST NOT reintentarse automáticamente ante un resultado desconocido.
- En la plataforma, el fallo de un run MUST quedar en el estado del run y en sus `run_events`;
  las tareas del worker MUST NOT reintentarse en forma automática salvo que la tarea lo declare.

**Rationale:** el pipeline procesa miles de registros; un error silencioso produce datos
incorrectos en SEDICI, que es peor que una ejecución detenida.

### IV. Tests por niveles

- Todo cambio de comportamiento MUST venir con tests unitarios offline y deterministas en
  `tests/unit/` (sin Docker, red ni LLM), y `pytest tests/unit -m "not eval and not llm_eval"`
  MUST pasar antes de dar una tarea por terminada. Los de la plataforma viven en
  `tests/unit/platform/` y usan dependencias sobrescritas en lugar de PostgreSQL.
- Los tests de integración (`tests/integration/`, que requieren `make up` o
  `docker-compose.platform.yml`) y las evals con LLM reales (`eval`, `llm_eval`) MUST correrse
  solo cuando el usuario lo pide, porque requieren servicios o consumen tokens. Una spec que
  cambie un agente LLM SHOULD indicar qué eval lo valida.
- Los tests nuevos MUST documentarse en el sitio de mkdocs (`tests/` es el `docs_dir`) y
  `mkdocs build --strict` MUST pasar.
- Los tests MUST verificar contratos y casos límite, no detalles triviales de implementación.

**Rationale:** separar niveles permite iterar rápido sin infraestructura y reservar lo caro
(servicios, tokens) para validaciones deliberadas.

### V. LLMs y servicios externos encapsulados

- Los system prompts MUST vivir en `agent_prompts/<agente>.md` y cargarse con
  `load_agent_prompt`; MUST NOT escribirse inline.
- Los modelos MUST obtenerse con `packages/bulk_import/utils/get_local_model.py` (`get_model`, `FallbackLLM`);
  los nodos MUST NOT instanciar clientes de proveedores directamente.
- DSpace, MinIO, el deduplicador, AIRA, Crossref, OpenAlex y Springer MUST accederse a través de sus
  MCP (`mcps/`) o de los clientes de `packages/clients/` (los que todavía no se extrajeron siguen
  en `packages/bulk_import/clients/`).
- `packages/clients` (I/O con servicios) y `packages/transforms` (lógica local) MUST NOT importar
  `langgraph`, `langchain*`, `packages.bulk_import`, `packages.platform` ni `apps`.
- Los clientes de `packages/clients` MUST reportar sus fallas con excepciones que tengan
  significado de negocio, no con errores del protocolo del servicio. Cada adaptador (nodo, MCP,
  app) las traduce a su idioma, y el catálogo de codes es del grafo.
- La salida de un LLM MUST validarse (esquema, reglas o verificación determinista) antes de
  usarse para transformar datos.

**Rationale:** centralizar prompts, modelos y clientes permite cambiar de proveedor, evaluar
prompts aislados y testear nodos con dobles sin tocar la lógica.

### VI. Trazabilidad y supervisión humana de los datos

- Cada ejecución MUST escribir sus artefactos intermedios en su workspace para que cualquier paso
  sea inspeccionable y reproducible: `runs/{source}_{timestamp}_{cant}` cuando corre suelto, o
  las zonas `inputs/`, `work/` y `artifacts/` del run en `/data` cuando corre en la plataforma.
  En la plataforma, todo acceso a esos archivos MUST pasar por `ArtifactStore`.
- Las decisiones con impacto en el repositorio (importación final, registros en cuarentena,
  errores `human_recoverable`) MUST pasar por un punto de revisión humana (`interrupt`) antes de
  ejecutarse. En la plataforma, cada `interrupt` MUST quedar registrado como `approval_request`
  y resolverse desde la bandeja.
- La reanudación de un HITL MUST ser determinista: reejecutar un nodo interrumpido MUST NOT
  repetir efectos secundarios ya realizados.
- Las acciones de usuarios con impacto (login, invitaciones, cambios de rol, resolución de HITL,
  cancelaciones) MUST registrarse en la auditoría.

**Rationale:** el destino es un repositorio institucional público; los operadores tienen que
poder auditar qué se importó, quién lo decidió y por qué.

### VII. Plataforma como monolito modular

- La aplicación MUST ser un solo código base (`apps/` + `packages/`) del que salen tres procesos:
  `api` (FastAPI, que también sirve `apps/web`), `worker` liviano y `worker-pipeline`, este
  último el único que importa `packages/bulk_import`.
- Los procesos MUST comunicarse solo a través de PostgreSQL (schemas `app`, `procrastinate` y
  `langgraph`) y del volumen `/data`; MUST NOT llamarse entre sí por HTTP.
- Todo cambio de esquema de base de datos MUST hacerse con una migración Alembic; MUST NOT
  crearse tablas desde el código de la aplicación.
- El código compartido MUST vivir en `packages/` (`platform`, `csv_rules` y los que vengan).
  `packages/` MUST NOT agregarse al `sys.path`, porque `platform` taparía el módulo de la stdlib.
- Las vistas MUST ser Jinja + HTMX, con HTMX vendorizado y sin build de Node. Una isla React
  MAY sumarse solo para una vista concreta y con un ADR que la justifique.

**Rationale:** pocas piezas y un solo deploy son operables por un equipo chico; la frontera por
PostgreSQL permite que una pausa HITL de días no ocupe procesos y que un reinicio no pierda runs.

### VIII. Autorización por permisos

- La autorización MUST decidirse por códigos de permiso del catálogo
  (`packages/platform/rbac/permissions.py`) con `require_permission`; el código MUST NOT comparar
  nombres de rol.
- Cada `kind` de HITL MUST tener un permiso asociado; un `kind` sin mapear MUST quedar reservado
  a administradores.
- Los permisos MUST recargarse en cada request y en cada tarea del worker a partir del
  `user_id`; MUST NOT confiarse en datos de permisos serializados en el job.
- Las sesiones MUST ser opacas, guardarse hasheadas y viajar en cookie `HttpOnly`; las requests
  mutantes MUST validar el `Origin`.

**Rationale:** los roles son configuración y cambian; los permisos son el contrato que el código
verifica. Recargarlos siempre hace que revocar un acceso tenga efecto inmediato.

### IX. Configuración solo por entorno

- El código MUST NOT contener URLs, hosts, puertos ni rutas absolutas fijas: todo se lee de
  variables de entorno (D10). Si falta una obligatoria, el componente que la usa MUST fallar con
  un mensaje que nombre la variable.
- Cada variable MUST figurar en el `.env*.example` correspondiente. Las obligatorias MUST tener
  un valor no vacío; quedan en blanco solo los secretos (credenciales, API keys, emails de
  contacto) y las opcionales cuyo comentario explica qué pasa si no se definen.

**Rationale:** el mismo código corre en el host y en contenedores con redes distintas; un default
escondido en el código funciona en una máquina y falla en otra sin explicar por qué.

## Restricciones técnicas y de estilo

- Python dentro del `.venv` del proyecto, dependencias con `pip` (extras de `pyproject.toml`
  para la plataforma); LangGraph 1.2.x.
- Documentación, comentarios, docstrings, specs, planes y tareas MUST estar en español; los
  identificadores de código MUST estar en inglés.
- Tipado explícito con `typing` estándar, pragmático (sin tipos que no aporten).
- Los nodos nuevos SHOULD ser async cuando hagan E/S, para poder usar `TimeoutPolicy`; una
  llamada bloqueante dentro de un `async def` MUST ir a un thread (`asyncio.to_thread`).
- Configs de crosswalk por defecto en `packages/bulk_import/scripts/crosswalk/configs/`.
- Cada decisión de arquitectura MUST registrarse en un ADR (`docs/adr/`), y la documentación
  técnica de la plataforma MUST mantenerse al día en `docs/platform/` en el mismo cambio.

## Flujo de desarrollo

- Cada feature MUST seguir el ciclo de Spec Kit: `/speckit-specify` → `/speckit-clarify` →
  `/speckit-plan` → `/speckit-tasks` → `/speckit-analyze` → (aprobación) → `/speckit-implement`,
  con aprobación del usuario entre fases. Los cambios triviales (typos, un fix de una línea)
  MAY saltearse el ciclo, pero no el principio I.
- Las features implementadas antes de adoptar Spec Kit se documentan como specs *as-built*:
  `spec.md` y `plan.md` que describen lo que existe y apuntan a su documentación, sin
  `tasks.md`.
- Las specs MUST seguir el roadmap acordado de la rama y numerarse en orden (`specs/NNN-*`).
- El `plan.md` MUST incluir el Constitution Check y justificar en "Complexity Tracking" cualquier
  violación.
- Ramas `feature/*` desde `develop`; Conventional Commits (`feat:`, `fix:`, `refactor:`,
  `test:`, `docs:`); un commit por fase cuando el usuario lo pide; sin `Co-Authored-By`.
- Antes de commitear, el código nuevo SHOULD pasar por el agente `code-reviewer` con el plan
  como referencia.

## Governance

- Esta constitución prevalece sobre cualquier otra práctica de Spec Kit. En caso de conflicto,
  `AGENTS.md` y `CLAUDE.md` se mantienen alineados con ella; las reglas de modificación de código
  de `AGENTS.md` y este documento dicen lo mismo y ninguna enmienda MAY relajarlas sin
  actualizar ambos.
- Enmiendas: se proponen con `/speckit-constitution`, el usuario las aprueba y se commitean con
  `docs: amend constitution to vX.Y.Z`.
- Versionado semántico: MAJOR para quitar o redefinir un principio; MINOR para agregar un
  principio o sección o ampliar materialmente una regla; PATCH para aclaraciones de redacción.
- Cumplimiento: `/speckit-plan` verifica el Constitution Check antes y después del diseño, y
  `/speckit-analyze` reporta como CRITICAL toda violación de un MUST.

**Version**: 2.1.1 | **Ratified**: 2026-12-16 | **Last Amended**: 2026-12-31
