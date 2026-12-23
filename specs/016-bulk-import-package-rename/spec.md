# Feature Specification: Renombre de `core` a `packages/bulk_import`

**Feature Branch**: `feature/f3-service-packages`
**Created**: 2026-12-22
**Status**: Aprobada
**Input**: Roadmap, F3, spec 016. Commit mecánico que mueve el pipeline de `core/` a
`packages/bulk_import/` y actualiza imports, `patch("core.…")`, `langgraph.json`, imágenes Docker
y documentación, sin cambios de comportamiento. Es el primer paso de la F3: las extracciones
siguientes (017–023) escriben directo en su lugar final, de modo que cada archivo se mueve una
sola vez.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - El pipeline corre igual desde su nueva ubicación (Priority: P1)

Un desarrollador corre los tests, `langgraph dev` o una importación desde la plataforma, y el
pipeline se comporta exactamente como antes del renombre. Solo cambió el nombre del paquete.

**Why this priority**: es la única razón de ser de la spec; un renombre que cambia el
comportamiento rompe la premisa de las extracciones que vienen después.

**Independent Test**: `pytest tests/unit -m "not eval and not llm_eval"` da el mismo resultado
que en `develop` antes del renombre (1278 pasan y 2 xfail de OpenAlex).

**Acceptance Scenarios**:

1. **Given** el repo después del renombre, **When** se corren los tests unitarios, **Then** pasan
   los mismos tests que antes, sin tests nuevos en xfail ni en skip.
2. **Given** `langgraph.json` actualizado, **When** se corre `langgraph dev`, **Then** el grafo
   `supervisor` carga desde `packages.bulk_import.graph`.
3. **Given** la imagen `pipeline` reconstruida, **When** el worker-pipeline toma un run nuevo,
   **Then** el run corre de punta a punta como antes.

---

### User Story 2 - Las rutas relativas a la raíz siguen apuntando a la raíz (Priority: P1)

El pipeline encuentra los prompts de `agent_prompts/`, el `.env` de la raíz, el workspace por
defecto (`runs/`) y los playbooks, aunque ahora el código esté un nivel más abajo.

**Why this priority**: hoy cinco módulos calculan la raíz del repo subiendo directorios desde
`__file__`. Si el código baja un nivel y nadie ajusta esos cálculos, el pipeline falla en tiempo
de ejecución (prompt no encontrado) o, peor, escribe los runs en `packages/runs/` sin avisar.

**Independent Test**: un test unitario verifica que la raíz calculada por el paquete contiene
`langgraph.json` y que la carpeta de prompts existe.

**Acceptance Scenarios**:

1. **Given** el paquete movido, **When** se carga un prompt con `load_agent_prompt`, **Then** lo
   lee de `agent_prompts/` en la raíz del repo.
2. **Given** `WORKSPACE_PATH` sin definir, **When** `SetupWorkspace` crea un run, **Then** lo crea
   en `runs/` de la raíz, igual que antes.

---

### User Story 3 - La plataforma sigue capturando los logs del pipeline (Priority: P2)

El log de un run muestra los avisos (`WARNING` o más) que emite el pipeline mientras corre un
tramo, igual que antes del renombre.

**Why this priority**: los loggers del pipeline se crean con `getLogger(__name__)`, así que su
nombre pasa de `core.…` a `packages.bulk_import.…`. El runner filtra por prefijo `"core"`: sin
ajustarlo, los avisos desaparecen del log del run sin que ningún test de integración lo note.

**Independent Test**: el test del colector de logs del runner emite con un logger
`packages.bulk_import.*` y el aviso aparece en los eventos del run.

**Acceptance Scenarios**:

1. **Given** un nodo que emite un `WARNING`, **When** corre el tramo en el worker-pipeline,
   **Then** el aviso aparece en el log del run.

---

### User Story 4 - La imagen liviana sigue sin el pipeline (Priority: P2)

La imagen 1 (`api`, `worker` liviano, `migrate`) sigue sin poder importar el pipeline, aunque
ahora el pipeline viva dentro de `packages/`.

**Why this priority**: es el principio VII de la constitución. Hoy la frontera es física
(`core/` no se copia a la imagen 1); al mover el pipeline a `packages/`, un `COPY packages` la
borraría.

**Independent Test**: `test_image_boundary` falla si importar la api carga `packages.bulk_import`,
y la imagen `platform` construida no contiene `packages/bulk_import/`.

**Acceptance Scenarios**:

1. **Given** la imagen `platform` reconstruida, **When** se lista `/app/packages`, **Then** no
   aparece `bulk_import`.
2. **Given** la api importada en un proceso limpio, **When** se listan los módulos cargados,
   **Then** ninguno empieza con `packages.bulk_import`.

### Edge Cases

- **Checkpoints anteriores al renombre:** el `State` guarda modelos pydantic (`ErrorContract`,
  `BatchSummary`, `ImportApproval`) y el serializador del checkpointer los persiste con su ruta
  de módulo (`core.errors.contract…`). Un run pausado en un HITL antes del renombre no se puede
  retomar después. No hay despliegue productivo, así que se acepta: los runs pendientes del
  entorno de desarrollo se cancelan antes de aplicar el cambio (ver Assumptions).
- **`core/graph_plan.py`:** experimento sin uso; se elimina en lugar de moverse (D3 del plan).
- **Texto que contiene `core` y no es el paquete:** `langchain_core`, `/api/core/…` de DSpace,
  `deduplicator/core/…` y "core" en `.specify/scripts`. El reemplazo no debe tocarlos.
- **Specs as-built y documentos de investigación:** describen el estado en que se escribieron;
  sus rutas `core/…` quedan como registro histórico (ver D4 del plan).
- **Scripts sueltos en la raíz** (`error_metrics_report.py`, `evaluate_curation_agent.py`,
  `run_re_extract_ocr.py`, `scripts/`, `tests/studio/`): también importan `core` y se actualizan.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El contenido de `core/` MUST quedar en `packages/bulk_import/` con la misma
  estructura interna, movido con `git mv` para conservar el historial.
- **FR-002**: Todo import, `patch("core.…")`, `importlib.import_module("core…")` y ruta de
  archivo `core/…` en código y tests MUST apuntar a `packages.bulk_import` /
  `packages/bulk_import/`. MUST NOT quedar referencias a `core` como paquete en código ejecutable.
- **FR-003**: Los cálculos de la raíz del repo desde `__file__` (`utils/config.py`,
  `utils/prompt_loader.py`, `utils/rag_context.py`, `clients/dspace_import_client.py`, los
  `sys.path.insert` de `agent/`) MUST seguir resolviendo a la raíz del repo.
- **FR-004**: El filtro de loggers del runner (`CAPTURED_LOGGERS`) MUST capturar los loggers de
  `packages.bulk_import`.
- **FR-005**: `langgraph.json`, `pyproject.toml`, `deploy/docker/app.Dockerfile` y
  `docker-compose.platform.yml` MUST apuntar a la nueva ubicación.
- **FR-006**: La imagen `platform` MUST NOT contener `packages/bulk_import/` (ni montarlo en
  desarrollo), y
  `test_image_boundary` MUST verificar que la api no carga `packages.bulk_import`.
- **FR-007**: La documentación vigente (`CLAUDE.md`, `AGENTS.md`, la constitución, `README.md`,
  `docs/`, los README de `tests/` y `.claude/agents/`) MUST nombrar la nueva ubicación.
- **FR-008**: El cambio MUST NOT alterar el comportamiento: sin cambios de lógica, de nombres de
  nodos, de `PIPELINE_STEPS`, de códigos de error ni de textos.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: `pytest tests/unit -m "not eval and not llm_eval"` da el mismo conteo que en
  `develop` (1278 pasan y 2 xfail), más los tests nuevos de FR-003.
- **SC-002**: un `grep` de `\bcore\.` y `core/` sobre código Python, configs y Docker (excluyendo
  `langchain_core`, `/api/core/` y los documentos históricos) no encuentra referencias al paquete.
- **SC-003**: `mkdocs build --strict` pasa.
- **SC-004**: `git log --follow packages/bulk_import/graph.py` muestra el historial previo al
  renombre.
- **SC-005**: un run real lanzado desde la web después de reconstruir las imágenes termina igual
  que antes (validación manual pedida por el usuario).

## Assumptions

- No hay despliegue productivo: aceptar que los checkpoints anteriores al renombre no se puedan
  retomar no afecta a ningún usuario. Antes de aplicar el cambio se cancelan los runs pendientes
  del entorno de desarrollo.
- La constitución nombra la consolidación como "F5"; el roadmap la absorbió en la F3. La
  enmienda que actualiza rutas y fase va en esta spec (versión PATCH: cambian rutas, no reglas).
- Las ramas abiertas de `develop` que tocan `core/` (si las hay) se rebasan después del merge;
  git detecta el renombre.
- `packages/` sigue fuera del `sys.path` (principio VII): el paquete se importa siempre como
  `packages.bulk_import`.
