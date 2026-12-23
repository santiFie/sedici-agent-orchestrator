# Implementation Plan: Renombre de `core` a `packages/bulk_import`

**Branch**: `feature/f3-service-packages` | **Date**: 2026-12-22 | **Spec**: [spec.md](./spec.md)

## Summary

Mover `core/` a `packages/bulk_import/` con `git mv` y reescribir con un script las referencias
al paquete (imports, `patch`, rutas). Aparte del reemplazo de texto, el renombre tiene tres
efectos que no se ven en un `grep` y que este plan resuelve a mano:

1. **Rutas relativas a la raíz:** cinco módulos suben directorios desde `__file__` para
   encontrar la raíz del repo; al bajar un nivel, apuntarían a `packages/`.
2. **Nombres de loggers:** `getLogger(__name__)` pasa de `core.…` a `packages.bulk_import.…`,
   y el runner filtra por el prefijo `"core"`.
3. **Frontera de la imagen 1:** hoy la frontera es que `core/` no se copia a esa imagen. Con el
   pipeline dentro de `packages/`, `COPY packages` lo metería.

## Technical Context

**Language/Version**: Python 3.12

**Primary Dependencies**: sin cambios

**Storage**: checkpoints de LangGraph en Postgres (ver riesgo R1)

**Testing**: pytest; tests nuevos para la raíz del repo; ajuste de `test_image_boundary` y del
colector de logs

**Target Platform**: host (`langgraph dev`) y contenedores (`platform`, `pipeline`)

**Project Type**: monorepo (`apps/` + `packages/`)

**Constraints**: sin cambios de comportamiento (FR-008); historial conservado (SC-004)

**Scale/Scope**: 102 archivos Python en `core/`; 168 archivos Python con referencias al paquete
(unos 620 imports y 160 strings de `patch`); unas 40 configs y documentos

## Constitution Check

| Principio | Estado |
|---|---|
| I. Aprobación humana | ✅ el plan se aprueba antes de tocar código; el script de reemplazo se revisa sobre el diff |
| II. Pipeline modular | ✅ spec de fase que declara la consolidación en su alcance; la estructura interna no cambia. La constitución la llama "F5" y se enmienda (D5) |
| II. `graph_plan.py` no se modifica | ✅ se elimina (D3) y la regla sale de la constitución (D5) |
| IV. Tests por niveles | ✅ tests unitarios en verde con el mismo conteo, más tests de la raíz |
| VII. Monolito modular | ✅ la imagen 1 sigue sin el pipeline (D2); `packages/` sigue fuera del `sys.path` |
| Flujo de desarrollo (ciclo completo de Spec Kit) | ⚠️ ver Complexity Tracking |

## Decisiones

**D1. Reemplazo con script y revisión del diff.** Un script de un solo uso (en el scratchpad, no
en el repo) reemplaza:

- `from core.` / `import core.` → `from packages.bulk_import.` / `import packages.bulk_import.`;
- strings `"core.…"` (patch, `import_module`, `getLogger`) → `"packages.bulk_import.…"`, con
  `(?<![\w/.])core\.` para no tocar `langchain_core.` ni `/api/core/`;
- rutas `"core", "scripts", …` y `/ "core" /` en tests → `"packages", "bulk_import", …`.

Después: `grep` de control (SC-002) y lectura del diff de los archivos que no son imports.

**D2. Imagen 1 sin el pipeline: copiar paquetes explícitos.** En el target `platform`,
reemplazar `COPY packages ./packages` por `COPY packages/__init__.py`, `packages/platform` y
`packages/csv_rules`. Alternativa descartada: un `.dockerignore` por target (Docker no lo
soporta en un mismo Dockerfile). Costo: un paquete nuevo de la plataforma hay que sumarlo a mano
(queda comentado en el Dockerfile). El target `pipeline` copia `packages` entero y deja de copiar
`core`.

Lo mismo pasa en desarrollo: el bloque común de volúmenes de `docker-compose.platform.yml` monta
`./packages` en `api` y `worker`, y el `--reload-dir packages` de uvicorn reiniciaría la api
cada vez que cambia el pipeline. En esos servicios se montan `./packages/__init__.py`,
`./packages/platform` y `./packages/csv_rules` por separado. El worker-pipeline sigue montando
`./packages` entero.

**D3. `graph_plan.py` se elimina.** Es un experimento que no usa el pipeline (decisión del
usuario, 2026-12-22). Se borra antes de mover el paquete, junto con las exclusiones que lo
nombran en `test_error_contract.py`, `test_async_blocking_calls.py` y `test_hitl_forms.py`, la
regla de `AGENTS.md`, la de la constitución y la de `.claude/agents/code-reviewer.md`, y la
mención en el docstring de `utils/rag_context.py`. Las menciones de
`arquitectura_bulk_import.md` quedan como antecedente histórico.

**D4. Documentos históricos sin tocar.** Las specs 001–015, `docs/investigacion/` y los
documentos de `tests/docs/` que describen cambios pasados (`cambios_pipeline_testing.md`,
`inventario_tests.md`) conservan sus rutas `core/…`: son el registro del estado en que se
escribieron. Se actualiza la documentación vigente (FR-007). Los links relativos de
`docs/investigacion/` quedan rotos, pero esa carpeta no está en el sitio de mkdocs.

**D5. Enmienda de la constitución (PATCH, 2.0.0 → 2.0.1).** Reemplazar las rutas `core/…` y la
mención a "F5" por la F3, y quitar la regla de `graph_plan.py` (el archivo ya no existe).

**D6. `__init__.py` en `packages/bulk_import/`.** Hoy `core/` es un namespace package (no tiene
`__init__.py`). `packages/platform` y `packages/csv_rules` sí lo tienen, y
`setuptools.packages.find` solo encuentra paquetes regulares. Se agrega uno vacío para que el
paquete sea regular como sus hermanos; las subcarpetas quedan como están.

## Cambios por archivo

### Código del paquete (ajustes a mano, además de los imports)

```text
packages/bulk_import/__init__.py                 # nuevo, vacío (D6)
packages/bulk_import/utils/config.py             # PROJECT_ROOT: "..", ".." → "..", "..", ".."
packages/bulk_import/utils/prompt_loader.py      # _PROJECT_ROOT: un .parent más
packages/bulk_import/utils/rag_context.py        # _PROJECT_ROOT: un .parent más
packages/bulk_import/clients/dspace_import_client.py  # _ENV_PATH: un ".." más
packages/bulk_import/agent/researcher_agent.py   # sys.path.insert: '../../..'
packages/bulk_import/agent/github_agent.py       # sys.path.insert: '../../..'
```

Las rutas relativas *dentro* del paquete (`state.py` → `scripts/crosswalk/configs`, `saf_node.py`
→ `scripts/dspace-csv-archive-master`, `helpers.py` → `schemas/`, `custom_regexes.json`) se
mueven junto con el código y no cambian.

### Plataforma

```text
apps/worker/pipeline_tasks.py     # import_module("core.graph") → "packages.bulk_import.graph"
apps/worker/pipeline_runner.py    # CAPTURED_LOGGERS = ("packages.bulk_import", "mcps")
apps/worker/pipeline_events.py    # solo comentarios que nombran core/
```

### Configuración, empaquetado y Docker

```text
langgraph.json                    # "packages.bulk_import.graph:graph"
pyproject.toml                    # include sin "core*"; comentario del encabezado
deploy/docker/app.Dockerfile      # D2; sin core/ en los mkdir/touch de las capas de dependencias
docker-compose.platform.yml       # D2: api/worker montan solo platform y csv_rules;
                                  # worker-pipeline sin ./core:/app/core ni "core" en watchfiles
.env.pipeline.example             # comentarios
requirements.txt                  # comentario
```

### Tests

```text
tests/**                           # imports y patch (script)
tests/unit/test_async_blocking_calls.py   # CORE_DIR → packages/bulk_import; mensajes
tests/unit/platform/test_hitl_forms.py    # CORE_DIR
tests/unit/errors/test_error_contract.py  # _CORE
tests/unit/platform/test_image_boundary.py  # módulo prohibido: packages.bulk_import
tests/unit/platform/test_pipeline_events.py # logger "packages.bulk_import.test_collector"
tests/unit/nodes/test_map_to_sedici_format_node.py, tests/unit/tools/test_deduplicator.py
tests/integration/**, tests/studio/run_pipeline.py   # rutas a scripts/crosswalk y configs
tests/unit/utils/test_project_paths.py    # nuevo (FR-003)
conftest.py                                # docstring
```

El test nuevo verifica que `PROJECT_ROOT` de `config.py` y la raíz de `prompt_loader` contienen
`langgraph.json`, que `AGENT_PROMPTS_DIR` existe y que `_ENV_PATH` de `dspace_import_client`
apunta a `<raíz>/.env`. Antes del renombre pasa, y si alguien olvida un `..` al mover el código,
falla.

### Scripts sueltos

```text
error_metrics_report.py, evaluate_curation_agent.py, run_re_extract_ocr.py, scripts/**
```

### Documentación vigente (FR-007)

```text
CLAUDE.md, AGENTS.md, README.md, arquitectura_bulk_import.md
.specify/memory/constitution.md   # D5
.claude/agents/code-reviewer.md
docs/platform/*.md, docs/adr/0001-*, docs/adr/0005-*, docs/curation_pipeline.md,
docs/separator_normalization_alternatives.md
tests/**/README.md, tests/docs/pipeline_steps_evaluation.md, tests/docs/guia_testing_curacion.md
apps/web/templates/partials/hitl_evidence.html   # texto que nombra core/
specs/ROADMAP.md                   # 016 implementada
```

## Orden de trabajo y commits

1. `docs(specs): add spec 016 (core renamed to packages/bulk_import)`: esta spec y el plan.
2. `refactor!: move core to packages/bulk_import`: `git mv`, script de reemplazo, ajustes a mano
   de código, plataforma, configs, Docker, tests y scripts, más el test nuevo. Va en un solo
   commit porque el movimiento y los imports no pueden separarse sin dejar los tests en rojo.
   Antes de commitear: `pip install -e ".[platform,dev]"` (el egg-info apunta a `core`), tests
   unitarios, `grep` de control y revisión con el agente `code-reviewer`. Incluye el borrado de
   `graph_plan.py` (D3).
3. `docs: point the documentation to packages/bulk_import`: documentación vigente, enmienda de
   la constitución y roadmap. `mkdocs build --strict`.

Validación pedida por el usuario: revisión con el agente `code-reviewer` y run real. `docker compose -f docker-compose.platform.yml
build`, verificar que la imagen `platform` no tiene `packages/bulk_import/` y lanzar un run real
(SC-005).

## Riesgos

- **R1. Checkpoints viejos.** Los modelos pydantic del `State` quedan serializados con la ruta
  `core.…`. Mitigación: cancelar los runs pendientes antes del cambio (Assumptions de la spec).
  Un alias `sys.modules["core"]` permitiría retomarlos, pero deja vivo el nombre viejo y no se
  justifica sin producción.
- **R2. Reemplazos de más.** `core` aparece en `langchain_core`, en rutas de la API de DSpace y en
  `.specify/scripts`. Mitigación: la expresión de D1 y la lectura del diff de los archivos que no
  son imports.
- **R3. Referencias dinámicas que el `grep` no ve.** Mitigación: los tests unitarios cargan casi
  todo el paquete y el test de rutas cubre los cálculos de la raíz. Los tests de integración y
  los evals, que no se corren, quedan cubiertos solo por el `grep`.

## Complexity Tracking

| Desvío | Por qué | Alternativa descartada |
|---|---|---|
| Sin `/speckit-clarify`, `tasks.md` ni `/speckit-analyze` | Renombre mecánico sin decisiones de producto; la única decisión abierta (D3) ya la resolvió el usuario. El orden de trabajo de arriba hace de lista de tareas | Ciclo completo: produce artefactos sin contenido nuevo para un cambio de un solo commit de código |
