# Crosswalk Agent — Documentación del flujo

## Resumen

El nodo `generate_source_crosswalk_config` genera el archivo JSON de configuración
que le indica al motor de crosswalk cómo transformar el CSV de un repositorio fuente
al formato genérico del deduplicador.

El nodo opera en **cuatro fases independientes** que separan responsabilidades:
mapeo semántico (LLM), detección de separador (Python), construcción del config (código)
y validación (determinista, sin LLM secundario).

---

## Flujo completo

```
CSV fuente
   │
   ▼
FASE 1 — Mapeo de columnas (LLM)
   Prompt: crosswalk_agent.md · Tool: save_column_mappings(mappings)
   El guardrail corrige mayúsculas en `left`, fuerza required=false y registra
   qué mapeos descartó y por qué. Si el LLM falla, el error es fatal.
   │
   ▼
FASE 2a — Separador entre candidatos deterministas (detect_separator)
   Lee la columna completa de author/subject (sin valores múltiples → no hay separador).
   Candidatos: literales conocidos, símbolos de los datos y regex aprobados.
   El LLM elige viendo hasta 5 filas con varios valores, antes y después.
   La elección se verifica con la heurística de 3 señales.
   │ ninguno sirve
   ▼
FASE 2b — ReAct (_phase2b_react_regex, máx. 5 iteraciones)
   Recibe por qué falló el anterior. Cada patrón se prueba sobre toda la columna;
   el final también tiene que pasar la heurística.
   │ regex desconocido, o ninguno
   ▼
SeparatorRegexReview (nodo HITL)
   accept · edit (regex) · literal (texto) · reject (no separar)
   │
   ▼
FASE 3 — Config JSON (crosswalk_config_<source>.json)
   │
   ▼
FASE 4 — Validación determinista (_validate_config_deterministic)
   Ejecuta el crosswalk sobre 3 filas y verifica las columnas críticas.
   Si faltan: un reintento que conserva los mapeos válidos. Si el reintento cambió
   la columna de autores o de temas, repite la Fase 2 (puede volver al HITL).
   Si sigue inválido: CROSSWALK_CONFIG_INVALID → ErrorReview (regenerar o abortar).
   Si falla el servicio: ErrorReview (reintentar más tarde), sin gastar LLM.
   │
   ▼
state["source_crosswalk_config"]
```

Un regex aprobado por el operador se guarda en la base de regex conocidos recién cuando el
config que lo usa pasa la Fase 4.

---

## Archivos involucrados

| Archivo | Rol |
|---|---|
| `node.py` | Nodos `GenerateSourceCrosswalkConfig`, `SeparatorRegexReview` y `FinalizeSourceCrosswalkConfig` |
| `helpers.py` | `detect_separator()`, `_validate_config_deterministic()`, caché de configs y drift |
| `packages/transforms/separators.py` | Lógica determinista: muestras, candidatos y heurística de 3 señales |
| `agent_prompts/crosswalk_agent.md` | Prompt de la Fase 1 |
| `agent_prompts/separator_selector.md` | Prompt de la Fase 2a |
| `agent_prompts/regex_react_agent.md` | Prompt de la Fase 2b |

---

## Heurística de 3 señales (`evaluate_separator`)

Se aplica a las filas con evidencia clara de varios valores. El separador se rechaza si alguna
señal aparece en más del 20 % de ellas:

| Señal | Ejemplo |
|---|---|
| Sub-segmentación | `"Pérez, J; Gómez, A"` queda entero |
| Sobre-segmentación | `"Pérez, J., Gómez, A."` separado por `,` deja iniciales sueltas |
| Pérdida de texto | `(\.)(?=[A-Z])` borra el punto de la inicial: el motor usa `re.sub`, no `re.split` |

---

## Decisiones de diseño

### ¿Por qué separar el mapeo del separador?

El LLM tiene dificultades cuando se le pide resolver simultáneamente:
- Un problema **semántico** (qué columna corresponde a qué campo)
- Un problema **técnico/simbólico** (construir un regex correcto)

Dividirlos en fases con responsabilidades únicas reduce la interferencia cognitiva y
mejora la tasa de éxito de ambas tareas.

### ¿Por qué candidatos deterministas y supervisión del LLM?

Python arma los candidatos y verifica el resultado; el LLM solo elige entre particiones que ya
están calculadas. El LLM distingue un autor de dos donde una regla no puede, y la heurística evita
que una elección equivocada llegue al config.

### ¿Por qué nunca se asume un separador?

Antes, si nada servía, se usaba `||` sin avisar y los autores quedaban pegados. Ahora decide el
operador (D19 de H6).

### ¿Por qué validación determinista?

Hubo un validador LLM secundario (`_validate_separator_with_llm`, con el prompt
`separator_validator.md`). Se eliminó del código porque:
1. No entendía la mecánica de `re.sub()` sobre zero-width assertions.
2. Producía falsos negativos que el agente principal no sabía cómo corregir.

La validación determinista verifica directamente si el output del crosswalk tiene
la estructura esperada, sin depender del razonamiento del LLM sobre regexes.
