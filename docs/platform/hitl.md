# Bandeja HITL: revisiones humanas del pipeline

[← Índice](README.md)

Cuando el pipeline necesita una decisión humana, un nodo llama a `ask_human(HitlRequest)` (`packages/bulk_import/utils/hitl.py`) y el grafo se pausa. La plataforma registra la pregunta en `approval_requests`, la muestra en la **Bandeja** a quien puede resolverla y, cuando alguien responde, reanuda el grafo en el worker-pipeline. Cómo detecta el worker la pausa está explicado paso a paso en [importaciones.md §9](importaciones.md#9-cómo-detecta-el-worker-que-el-grafo-se-pausó-en-un-hitl).

## 1. Los HITL del pipeline

| `kind` | Nodo | Pregunta | Permiso |
|---|---|---|---|
| `validate_regex` | `SeparatorRegexReview` | ¿El regex propuesto separa bien los valores múltiples? | `hitl:validate_regex` |
| `error_review` | `ErrorReview[<nodo>]` | Un nodo dejó un error que un humano puede resolver: ¿reintentar, corregir (p. ej. cambiar la colección o subir un CSV) o cancelar el lote? | `hitl:error_review` |
| `approve_import` | `ApproveImport` | El dry-run terminó bien: ¿importar definitivamente? | `hitl:approve_import` |

`error_review` es la revisión genérica del contrato de errores (`packages/bulk_import/errors/review.py`). La tienen los nodos con `review=True` en `packages/bulk_import/errors/profiles.py`: PDFIngest, GenerateSourceCrosswalkConfig, FinalizeSourceCrosswalkConfig, MapSourceToGeneric, MapSediciToGeneric, Deduplicate, MapToSediciFormat, ValidateDspaceTarget y DryRunImport. El título, las opciones y la evidencia salen del catálogo de errores (`packages/bulk_import/errors/catalog.py`), según el `code` del error.

Hasta la spec 015 existían `dedup_error_review` y `dspace_target_review`, con los permisos `hitl:dedup_review` y `hitl:dspace_target`. La migración `0006` los retiró: dio `hitl:error_review` a los roles que tenían alguno de ellos, pasó a ese permiso las `error_review` pendientes que se habían guardado con el permiso de respaldo `admin:roles.manage`, y cerró como `failed` (no retomables) los runs que habían quedado en pausa en esos HITL, porque el nodo donde se pausaron ya no existe.

El mapeo `kind` → permiso vive en la plataforma (`packages/platform/approvals/models.py::KIND_PERMISSIONS`), no en `packages/bulk_import`: el pipeline no sabe de usuarios. Un `kind` nuevo sin mapear queda reservado a quien tiene `admin:roles.manage` y se registra un warning. El test `tests/unit/platform/test_hitl_forms.py` recorre `packages/bulk_import` buscando `HitlRequest(kind=...)` y falla si alguno no está mapeado.

## 2. Quién ve y quién resuelve

- **Ver** una solicitud: quien puede ver el run (su creador, o quien tiene `runs:view_all`). Si no, 404.
- **Resolver**: además, tener el permiso del `kind` y que el run esté en `waiting_approval`.
- La **Bandeja** (`/approvals`) lista las pendientes que el usuario puede resolver.
- Roles de sistema por defecto: `catalogador` y `revisor` tienen los tres permisos `hitl:*`; `admin`, todo. Se pueden cambiar desde la administración de roles.

## 3. Ciclo de una solicitud

| Estado | Significa |
|---|---|
| `pending` | Esperando respuesta |
| `resolved` | Alguien respondió (`response`, `resolved_by`, `resolved_at`) |
| `cancelled` | Se canceló el run antes de que alguien respondiera |
| `superseded` | Ya no se puede responder: un tramo nuevo del grafo generó otra pregunta mientras esta seguía pendiente |

**Resolver una sola vez.** `approvals.resolve()` hace `UPDATE ... WHERE status = 'pending'`: si dos personas responden a la vez, solo una gana y la otra recibe «Otra persona respondió esta solicitud antes» (409).

Después de resolver, la api pone el run en `queued` y encola `bulk_import_resume` con `resume = {interrupt_id: respuesta}`. `interrupt_id` es el id del interrupt de LangGraph que se guardó al registrar la solicitud.

## 4. Cómo se dibuja un `HitlRequest`

Una sola vista para todos los HITL (`apps/web/templates/approvals/detail.html`):

- `title`, `severity` (borde de color) y `summary` en markdown.
- `feedback`, si la respuesta anterior fue inválida.
- Un parcial por bloque de `evidence` (`partials/hitl_evidence.html`): `text` (markdown), `key_value` (lista), `table`, `code`, `diff` (antes/después).
- Un formulario por opción (`partials/hitl_option_form.html`), con los campos de su `fields_schema`.

**Markdown:** `markdown-it-py` en modo CommonMark con HTML deshabilitado. El HTML crudo del texto se escapa y los links `javascript:` se descartan.

**Campos de formulario** (`apps/web/hitl_forms.py::form_fields`): se soporta el subconjunto de JSON Schema que usan los HITL. Si aparece otro, el widget es `unsupported` y el test de formularios falla.

| JSON Schema | Widget |
|---|---|
| `string` | texto (con `minLength`/`maxLength`) |
| `string`, `format: uuid` | texto con patrón de UUID |
| `string`, `format: file-path` | **subida de archivo** |
| `integer` / `number` | número (con `minimum`/`maximum`) |
| `boolean` | checkbox |
| `enum` | select |

## 5. Validación de la respuesta

1. **En la api, antes de encolar** (`apps/api/import_flows.py`): los valores del formulario (todo string) se convierten a los tipos del schema (`coerce_form_values`) y se validan con `jsonschema` contra el `fields_schema` de la opción (`validate_values`). Si algo falla, el formulario muestra el error y el run sigue en pausa.
2. **En el grafo, como red de seguridad:** `ask_human` valida con el modelo pydantic del nodo. Si la respuesta no pasa, vuelve a preguntar con el motivo en `feedback`: para la plataforma es una pausa nueva (otro `interrupt_id`); la solicitud respondida ya quedó como `resolved` (con la respuesta rechazada), cualquier otra que siguiera `pending` pasa a `superseded` y se crea una nueva solicitud `pending`.

## 6. Campos de archivo (`format: file-path`)

`error_review` de `Deduplicate` (code `DEDUP_DATA_REJECTED`) → opción `provide_manual_csv` pide `csv_path`, una ruta del servidor. En `packages/bulk_import` el campo está marcado con `json_schema_extra={"format": "file-path"}`. La web lo muestra como subida de archivo; la api guarda el archivo en `inputs/hitl_<id>_csv_path.csv` del run y responde al grafo con esa ruta, que el worker-pipeline ve en el mismo volumen `/data`. El contrato del HITL no cambia: el nodo sigue recibiendo un string.

Por la API JSON (`POST /api/approvals/{id}/resolve`) no se aceptan rutas del servidor en campos `format: file-path` (devuelve `422`); las opciones con archivo se resuelven desde la web.

## 7. Agregar un HITL nuevo al pipeline

1. En el nodo, armar el `HitlRequest` con un `kind` nuevo y llamar a `ask_human()` (ver `packages/bulk_import/utils/hitl.py`; el `interrupt()` va en su propio nodo).
2. Agregar el permiso en `packages/platform/rbac/permissions.py`, mapearlo en `KIND_PERMISSIONS` y crear una migración que llame a `seed_permissions()`.
3. Si un campo usa un tipo de JSON Schema que la tabla de §4 no soporta, extender `form_fields()` y la macro.
4. Correr `pytest tests/unit/platform/test_hitl_forms.py`.
