# Data Model: Plataforma alineada con el contrato de errores (015)

No hay tablas ni columnas nuevas. Cambian datos de catálogo, el estado de algunas filas existentes
y la forma de dos payloads de `run_events`.

## Catálogo de permisos (`app.permissions`)

| Código | Antes | Después |
|---|---|---|
| `hitl:validate_regex` | ✓ | ✓ |
| `hitl:dedup_review` | ✓ | — (se borra) |
| `hitl:dspace_target` | ✓ | — (se borra) |
| `hitl:error_review` | — | ✓ «Resolver las revisiones de errores del pipeline (reintentar, corregir o cancelar)» |
| `hitl:approve_import` | ✓ | ✓ |

`HITL_PERMISSIONS` en `packages/platform/rbac/permissions.py` pasa a
`[HITL_VALIDATE_REGEX, HITL_ERROR_REVIEW, HITL_APPROVE_IMPORT]`. Los roles de sistema
`catalogador` y `revisor` lo reciben a través de esa lista.

## Mapeo `kind` → permiso (`KIND_PERMISSIONS`)

| `HitlRequest.kind` | Permiso |
|---|---|
| `validate_regex` | `hitl:validate_regex` |
| `error_review` | `hitl:error_review` |
| `approve_import` | `hitl:approve_import` |

`dedup_error_review` y `dspace_target_review` salen del mapeo. Si aparecieran, se comportan como
cualquier tipo sin mapear: quedan reservados a `admin:roles.manage` y se registra un warning.

**Invariante (test):** el conjunto de kinds de `HitlRequest(kind="...")` en `core` (sin
`graph_plan.py`) es igual a las claves de `KIND_PERMISSIONS`.

## Asignaciones de roles (`app.role_permissions`)

La migración 0006 agrega a `hitl:error_review` todo rol que tenía `hitl:dedup_review` o
`hitl:dspace_target`, y borra esos dos permisos; el `ON DELETE CASCADE` quita sus asignaciones.

## Solicitudes `error_review` con el permiso de respaldo

Las solicitudes `error_review` **pendientes** que se crearon antes de la 0006 se guardaron con
`required_permission = admin:roles.manage`, porque el tipo todavía no tenía permiso propio. La
0006 las pasa a `hitl:error_review`; las ya resueltas conservan el permiso que tenían. El
downgrade hace lo inverso.

## Solicitudes y runs afectados (FR-003a)

Afecta a un run en `waiting_approval` con al menos una solicitud `pending` de un kind viejo.

```text
approval_request: pending ──(0006)──▶ cancelled      (todas las pending del run)
run:              waiting_approval ──(0006)──▶ failed (resumable=false, finished_at=now,
                                                       error="El pipeline cambió …")
run_events:       + error {message}, + status {status: "failed"}
audit_events:     + imports.closed_by_migration (actor_id NULL, target run_id,
                    data {migration: "0006", kinds: [...]})
```

Las solicitudes ya `resolved`, `cancelled` o `superseded` no cambian, y conservan su
`required_permission` histórico.

## Payload de `run_events`

### `progress` (cambia `node_error`)

```text
node_error: {
  code:     str   # code del catálogo, ej. "DEDUP_DATA_REJECTED"
  category: str   # transient | agent_recoverable | human_recoverable | fatal | unresolved
  message:  str   # ≤ 2000 caracteres
}
```

Los eventos viejos con `node_error: str` siguen dibujándose como texto.

### `recovery` (nuevo)

Un evento por grupo `(level, outcome, code)` de los pasos nuevos de una tarea hoja (sin
`reported`):

```text
{
  node:       str          # nodo que registró los pasos
  phase:      str          # fase (misma etiqueta que progress)
  level:      int          # 0 automático · 1 agente · 2 operador · 3 fatal/sin resolver
  outcome:    str          # resolved | escalated | quarantined | retried | continued |
                           # aborted | empty_batch | fatal | unresolved
  code:       str | null   # null si no se clasificó (lo absorbió la RetryPolicy)
  count:      int          # ≥ 1
  attempts:   int | null   # máximo del grupo
  duration_s: float | null # máximo del grupo (nivel 2 resolved)
  message:    str          # texto ya armado para la bitácora
}
```

**Reglas de validación:**

- Un mismo `RecoveryEvent.id` cuenta una sola vez por tramo.
- Como máximo 200 eventos `recovery` por tramo; lo que pase del tope se resume en un `log`
  WARNING.
- Nunca se copian el estado del grafo ni el `context` del error.
