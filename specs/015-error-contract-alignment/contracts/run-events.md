# Contrato: eventos de un run de importación (cambios de la 015)

Se suma a la tabla de eventos de [docs/platform/importaciones.md §6](../../../docs/platform/importaciones.md).
Lo consumen la web (`partials/run_event.html`), el SSE (`GET /api/runs/{id}/events`) y cualquier
cliente de la API JSON.

## `progress`

Sin cambios, salvo `node_error`:

| Campo | Antes | Después |
|---|---|---|
| `node_error` | `str` (repr del `ErrorContract`) | `{code, category, message}` u omitido |

Los clientes MUST aceptar las dos formas: en la base quedan eventos viejos.

Cuando un nodo lanza una excepción y su `error_handler` la traduce, el `progress` del nodo se
emite al terminar el handler, con el `node_error` que dejó y la duración desde que empezó el nodo.

## `recovery` (nuevo)

Se emite cuando una tarea hoja (nodo, handler de error o revisión humana) termina con
`recovery_events` nuevos. Va después del `progress` de esa tarea.

| Campo | Tipo | Notas |
|---|---|---|
| `node` | str | Nodo dueño de los pasos (p. ej. `PDFIngest`, `ErrorReview[Deduplicate]` registra con `node=Deduplicate`) |
| `phase` | str | Etiqueta de fase, como en `progress` |
| `level` | int 0–3 | |
| `outcome` | str | Cualquiera de `RecoveryOutcome`, salvo `reported` |
| `code` | str \| null | |
| `count` | int ≥ 1 | Pasos agrupados |
| `attempts` | int \| null | Máximo del grupo |
| `duration_s` | float \| null | Máximo del grupo |
| `message` | str | `<nodo> · <nivel> · [<count> ]<resultado> (<code> o «sin código»)`; la cantidad solo si `count > 1`. Ej.: «ValidateDspaceTarget · Operador · reintentó (DSPACE_COLLECTION_NOT_FOUND)», «PDFIngest · Reintento automático · 12 a cuarentena (PDF_EXTRACTION_FAILED)» |

**Garantías:**

- Un paso del pipeline aparece en a lo sumo un evento `recovery` (deduplicado por id en el tramo).
- Como máximo hay 200 eventos `recovery` por tramo. Lo que excede el tope se informa con un `log`
  WARNING: «Se omitieron N eventos de recuperación de este tramo.».
