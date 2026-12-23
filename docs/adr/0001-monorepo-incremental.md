# ADR 0001: Evolucionar este repositorio a un monorepo incremental

- **Estado:** Aceptado
- **Fecha:** 2026-11-30
- **Actualización (2026-12-22):** el renombre de `core` a `packages/bulk_import` se adelantó a la
  fase 3 (spec 016), para mover cada archivo una sola vez antes de las extracciones. Las rutas
  `core/` de este ADR describen el estado en que se escribió.

## Contexto

El repositorio contenía solo el pipeline de importación (`core/`). La tesis necesita, además:

- Una aplicación web con varios usuarios y roles.
- Un agente que invoque herramientas sueltas por MCP: crosswalk, deduplicación, extracción y enriquecimiento.
- La posibilidad de exponer el pipeline end-to-end como una herramienta más de ese agente.

Las herramientas sueltas y el pipeline tienen que compartir la misma lógica de dominio.

## Decisión

Este mismo repositorio evoluciona hacia un monorepo con `apps/` (puntos de entrada: `api`, `web`, `worker`) y `packages/` (código compartido: `platform`, y más adelante `domain`, `agents` y `bulk_import`). La migración es **incremental, por fases**, cada una en una rama que sale de `develop`. En ningún momento se rompe el pipeline:

1. Plataforma base (esta fase), sin tocar `core/`.
2. Pipeline como run del worker.
3. Extracción de la capa de dominio.
4. Agente y MCP propio.
5. Consolidación: `core` → `packages/bulk_import`, `mcps` → `services/mcps`.

## Alternativas consideradas

- **Repo nuevo, copiando el código:** se perdía la historia de git y había que mantener dos copias del pipeline durante la transición.
- **Varios repos (app + pipeline como paquete instalable):** la capa de dominio la necesitan el pipeline y el MCP del agente. Cada cambio de firma implicaría publicar versiones en varios repos. Es demasiado costo para un equipo chico.

## Consecuencias

- Se conserva la historia, y los cambios que cruzan capas se hacen en un único commit.
- El renombre de `core` (unas 350 líneas de imports y 103 `patch("core.…")` en tests) se posterga a la fase 5. Mientras tanto conviven `core/` y `packages/`.
- `pyproject.toml` empaqueta `apps`, `packages` y `core`. Las dependencias del pipeline siguen en `requirements.txt` hasta la fase 2.
- La carpeta `packages/` no se agrega nunca sola al `sys.path`, porque `platform` taparía el módulo de la stdlib. Siempre se importa como `packages.platform`.
