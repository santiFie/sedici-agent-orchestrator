# Data Model: Importación y validación en DSpace

Sin cambios de base de datos ni del `State`.

## SafBatch (entrada)

| Campo | Tipo | Regla |
|---|---|---|
| `saf_dir` | ruta | Tiene que existir; se consume sin modificarlo |
| `collection` | texto | UUID de la colección destino |
| `exclude_bitstreams` | booleano | Por defecto, verdadero |

**Identidad**: colección, nombres relativos y contenido del SAF. Usa el mismo cálculo que hoy, para
reconocer los registros existentes. `exclude_bitstreams` no participa, como hoy.

## ImportLaunch (registro de envío)

Archivo `import_launch_<identidad>.json` en el workspace.

| Campo | Tipo | Regla |
|---|---|---|
| `launched_at` | fecha ISO | Existente |
| `collection` | texto | Existente |
| `saf_dir` | ruta | Existente |
| `base_url` | texto, opcional | Nuevo. Un id de proceso solo vale en el DSpace que lo creó |
| `process_id` | texto, opcional | Nuevo. Se escribe apenas DSpace lo informa |

Los registros anteriores no tienen los campos nuevos y se leen como «sin id». Uno ilegible cuenta como
enviado: ante la duda, no se reenvía.

```text
(no existe) ──crear──→ enviado, sin id ──DSpace informa el id──→ enviado, con id
     ▲                        │
     └── rechazo explícito ───┘
```

No se borra al terminar, ni bien ni mal: evita el reenvío.

## ImportResult (salida)

| Campo | Tipo | Regla |
|---|---|---|
| `status` | `COMPLETED`, `FAILED` o `UNKNOWN` | Ante la duda, `UNKNOWN` |
| `process_id` | texto, opcional | Presente siempre que se conozca |
| `detail` | texto | Motivo, o final del log si el proceso falló |
| `mapfile` | texto, opcional | Puede existir también con `FAILED`; siempre vacío en la prueba en seco |

| `status` | Finalización del nodo |
|---|---|
| `COMPLETED` | ninguna |
| `FAILED` | `IMPORT_FAILED` |
| `UNKNOWN` | `IMPORT_OUTCOME_UNKNOWN` |

## Run (plataforma)

| Situación | Hoy | Con esta spec |
|---|---|---|
| El worker muere en `ImportToDspace` | `failed`, no retomable | `interrupted`, retomable |
| Excepción dentro de `ImportToDspace` | `failed`, no retomable | `failed`, retomable |
| El nodo cierra con `IMPORT_FAILED` o `IMPORT_OUTCOME_UNKNOWN` | `failed`, no retomable | sin cambios |
