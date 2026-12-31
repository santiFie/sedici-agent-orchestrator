# Contrato: cliente de DSpace

Interfaz que usan el pipeline y el MCP. Todas las operaciones son síncronas.

## `packages.clients.dspace.DSpaceClient`

`DSpaceClient(base_url, email, password)`. No hace pedidos al crearse. Si falta un dato, el primer
pedido lanza `ServiceNotConfigured`.

| Método | Devuelve |
|---|---|
| `login()` | nada |
| `get`, `post`, `put`, `patch`, `delete`, `post_uri_list`, `get_content` | lo mismo que hoy |
| `get_collection(uuid)` | la colección; `ResourceNotFound` si no existe |
| `launch_script(name, parameters, upload=None)` | la respuesta de DSpace; un diccionario sin `processId` si es ilegible |
| `get_process(process_id)` | el proceso |
| `process_files(process_id)` | los archivos que generó |
| `download_process_file(files, file_type)` | el texto del archivo, o nada si no está en la lista |

Los pedidos aceptan `timeout`. Sin él usan `(5, 60)`.

**Errores** (`service="dspace"`, con `http_status` y `detail` si hubo respuesta):

| Lo que pasa | Excepción |
|---|---|
| Timeout de red | `ServiceTimeout` |
| Sin conexión o respuesta cortada; `408`, `429`, `502`, `503`, `504` | `ServiceUnavailable` |
| `401` después de renovar la sesión, `403` | `AuthRejected` |
| `404` | `ResourceNotFound` |
| `404` o respuesta sin token en el login; `405`; respuesta ilegible | `ProtocolMismatch` |
| Otro `4XX` | `RequestRejected` |
| Otro `5XX` | `ServiceFailed` |

## `packages.clients.dspace_import.SafImporter`

`SafImporter(client)`.

### `dry_run(batch) -> ImportResult`

- No deja registro ni cambia nada en DSpace.
- Lanza las excepciones del cliente si falla el login o el envío, para que el nodo pueda reintentar.
- También las lanza si, con el proceso ya creado, DSpace no responde hasta vencer el plazo o rechaza
  las credenciales: el run se pausa o corta con la causa real, igual que si fallara el envío
  (historia 3, escenario 2).
- Un proceso fallido, o que sigue corriendo al vencer el plazo, se informa en el `ImportResult`. No
  descarga el mapfile.

### `import_batch(batch, *, workspace, mapfile_path=None) -> ImportResult`

Garantías:

1. Como máximo un envío por lote y workspace.
2. No lanza `ServiceError`: toda falla del servicio es un `ImportResult`.
3. `FAILED` significa que DSpace no procesó el pedido, o que informó que el proceso falló.
4. Si el lote ya se envió, no lo reenvía: espera el proceso registrado o devuelve `UNKNOWN`.
5. Termina en menos de 420 s, salvo que se cuelgue el propio envío.

Una excepción que no es del servicio (un bug, un SAF inexistente) se propaga. Si ocurre después de
crear el registro, el registro queda.

### Funciones sin registro de envío

Las usan `SafImporter` y las tools del MCP.

| Función | Comportamiento |
|---|---|
| `zip_saf(saf_dir) -> bytes` | Comprime el directorio con rutas relativas, como hoy |
| `wait_for_process(client, process_id, timeout) -> dict` | Devuelve el proceso cuando termina, bien o mal. Tolera `ServiceUnavailable` y `ServiceFailed` hasta el plazo. Si vence, lanza `JobTimedOut` con el último estado conocido en `detail` |

## Tools del MCP

Nombres y parámetros: [mcp-tools-baseline.json](./mcp-tools-baseline.json). Las respuestas conservan
sus claves y textos, con las excepciones de FR-010: una falla de conexión, un login rechazado o una
respuesta ilegible devuelven `{"error": ...}` en lugar de una excepción, y un corte que dura hasta el
final de la espera se informa con `status` `UNKNOWN`.
