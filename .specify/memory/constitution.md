<!--
Sync Impact Report
==================
Version change: (template sin completar) → 1.0.0
Modified principles: ninguno (primera ratificación)
Added principles:
  - I. Aprobación humana antes de cambiar código (NO NEGOCIABLE)
  - II. Grafo modular con estado único
  - III. Contrato de errores explícito
  - IV. Tests por niveles
  - V. LLMs y servicios externos encapsulados
  - VI. Trazabilidad y supervisión humana de los datos
Added sections:
  - Restricciones técnicas y de estilo
  - Flujo de desarrollo
  - Governance
Removed sections: ninguna
Templates revisados (sin modificar, leen la constitución en tiempo de ejecución):
  - .specify/templates/plan-template.md (Constitution Check) ✅ compatible
  - .specify/templates/spec-template.md ✅ compatible
  - .specify/templates/tasks-template.md ✅ compatible
Follow-up TODOs: ninguno
-->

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

### II. Grafo modular con estado único

- El pipeline MUST mantenerse como un grafo de LangGraph de subgrafos secuenciales (Ingest →
  CrosswalkDedup, con Enrichment adentro → Export). La estructura general de `core/` y de los
  subgrafos MUST NOT cambiar salvo pedido explícito.
- La lógica MUST vivir en `core/nodes/`; los archivos de `core/subgraphs/` solo cablean nodos y
  routing.
- Todos los grafos MUST compartir el `State` de `core/state.py`. Los nodos MUST devolver dicts
  parciales con paths a artefactos (CSV/JSON) del workspace, no DataFrames ni objetos grandes.
- Agregar, renombrar o reordenar un nodo MUST actualizar en el mismo cambio `PIPELINE_STEPS` y
  `_NODE_FUNCTIONS` de `core/graph.py`.
- `core/graph_plan.py` es un experimento y MUST NOT tomarse como referencia ni modificarse.

**Rationale:** un estado único y nodos sin lógica de cableado mantienen el grafo legible,
testeable paso a paso (`run_pipeline_until_step`) y serializable por el checkpointer.

### III. Contrato de errores explícito

- Todo error funcional MUST reportarse con el `ErrorContract` (`core/errors/`), con un `code` del
  catálogo central y una categoría (`transient`, `agent_recoverable`, `human_recoverable`,
  `fatal`, `unresolved`), en `state["node_errors"][<nodo>]` y `pipeline_status`.
- Lo inesperado MUST NOT capturarse genéricamente: un `except Exception` que oculta un bug está
  prohibido. Las degradaciones (ítems omitidos, enriquecimientos fallidos, cuarentenas) MUST
  quedar visibles en el estado y en las métricas de errores.
- Reintentos y timeouts MUST usar las primitivas de LangGraph (`RetryPolicy`, `TimeoutPolicy`,
  `error_handler`) en lugar de routers o bucles propios.
- Las operaciones no idempotentes contra servicios externos (p. ej. la importación en DSpace)
  MUST NOT reintentarse automáticamente ante un resultado desconocido.

**Rationale:** el pipeline procesa miles de registros; un error silencioso produce datos
incorrectos en SEDICI, que es peor que una ejecución detenida.

### IV. Tests por niveles

- Todo cambio de comportamiento MUST venir con tests unitarios offline y deterministas en
  `tests/unit/` (sin Docker, red ni LLM), y `pytest tests/unit -m "not eval and not llm_eval"`
  MUST pasar antes de dar una tarea por terminada.
- Los tests de integración (`tests/integration/`, requieren `make up`) y las evals con LLM reales
  (`eval`, `llm_eval`) MUST correrse solo cuando el usuario lo pide, porque requieren servicios o
  consumen tokens. Una spec que cambie un agente LLM SHOULD indicar qué eval lo valida.
- Los tests nuevos MUST documentarse en el sitio de mkdocs (`tests/` es el `docs_dir`) y
  `mkdocs build --strict` MUST pasar.
- Los tests MUST verificar contratos y casos límite, no detalles triviales de implementación.

**Rationale:** separar niveles permite iterar rápido sin infraestructura y reservar lo caro
(servicios, tokens) para validaciones deliberadas.

### V. LLMs y servicios externos encapsulados

- Los system prompts MUST vivir en `agent_prompts/<agente>.md` y cargarse con
  `load_agent_prompt`; MUST NOT escribirse inline.
- Los modelos MUST obtenerse con `core/utils/get_local_model.py` (`get_model`, `FallbackLLM`);
  los nodos MUST NOT instanciar clientes de proveedores directamente.
- DSpace, MinIO, el deduplicador, Crossref, OpenAlex y Springer MUST accederse a través de sus
  MCP (`mcps/`) o de los clientes de `core/clients/`.
- La salida de un LLM MUST validarse (esquema, reglas o verificación determinista) antes de
  usarse para transformar datos.

**Rationale:** centralizar prompts, modelos y clientes permite cambiar de proveedor, evaluar
prompts aislados y testear nodos con dobles sin tocar la lógica.

### VI. Trazabilidad y supervisión humana de los datos

- Cada ejecución MUST escribir sus artefactos intermedios en su workspace
  `runs/{source}_{timestamp}_{cant}` para que cualquier paso sea inspeccionable y reproducible.
- Las decisiones con impacto en el repositorio (importación final, registros en cuarentena,
  errores `human_recoverable`) MUST pasar por un punto de revisión humana (`interrupt`) antes de
  ejecutarse.
- La reanudación de un HITL MUST ser determinista: reejecutar un nodo interrumpido MUST NOT
  repetir efectos secundarios ya realizados.

**Rationale:** el destino es un repositorio institucional público; los operadores tienen que
poder auditar qué se importó y por qué.

## Restricciones técnicas y de estilo

- Python dentro del `.venv` del proyecto, dependencias con `pip`; LangGraph 1.2.x.
- Documentación, comentarios, docstrings, specs, planes y tareas MUST estar en español; los
  identificadores de código MUST estar en inglés.
- Tipado explícito con `typing` estándar, pragmático (sin tipos que no aporten).
- Los nodos nuevos SHOULD ser async cuando hagan E/S, para poder usar `TimeoutPolicy`.
- Configs de crosswalk por defecto en `core/scripts/crosswalk/configs/`; nada de rutas absolutas
  nuevas en el código del pipeline.

## Flujo de desarrollo

- Cada feature MUST seguir el ciclo de Spec Kit: `/speckit-specify` → `/speckit-clarify` →
  `/speckit-plan` → `/speckit-tasks` → `/speckit-analyze` → (aprobación) → `/speckit-implement`.
  Los cambios triviales (typos, un fix de una línea) MAY saltearse el ciclo, pero no el
  principio I.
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

**Version**: 1.0.0 | **Ratified**: 2026-12-16 | **Last Amended**: 2026-12-16
