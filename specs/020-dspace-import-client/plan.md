# Implementation Plan: Importación y validación en DSpace

**Branch**: `feature/f3-020-dspace-import` | **Date**: 2026-12-31 | **Spec**: [spec.md](./spec.md)

## Summary

1. Mover el cliente HTTP de DSpace a `packages/clients/dspace.py`, con excepciones de negocio.
2. Poner las reglas de la importación (registro de envío, espera, resultado, mapfile) en
   `packages/clients/dspace_import.py`. El registro guarda el id del proceso y permite retomar.
3. Dejar los tres nodos de DSpace como adaptadores.
4. Permitir «Retomar» en la plataforma si el run se cortó durante la importación.
5. Hacer que el MCP use el cliente y sacar `mcps/` de la imagen del pipeline.

Los motivos y las alternativas están en [research.md](./research.md); los modelos, en
[data-model.md](./data-model.md); la interfaz, en
[contracts/dspace-client.md](./contracts/dspace-client.md).

## Technical Context

**Language/Version**: Python 3.12 (pipeline) y 3.11 (imagen del MCP)

**Primary Dependencies**: `requests` y `pydantic`, ya presentes. La imagen del MCP suma `httpx`,
`minio` y `pydantic`, que `packages.clients` importa

**Storage**: `import_launch_<hash>.json` en el workspace del run; mismo nombre y hash que hoy, con
dos campos nuevos. Sin migraciones

**Testing**: pytest offline con un DSpace simulado a nivel de sesión HTTP

**Target Platform**: imagen `pipeline` e imagen `dspace-mcp`; la imagen 1 no cambia

**Project Type**: monolito modular con pipeline LangGraph

**Performance Goals**: ninguno nuevo

**Constraints**: plazos actuales (300 s de espera, 420 s del nodo); no tocar `enrichment_nodes.py`,
`saf_node.py` ni el formato del SAF; no cambiar el grafo

**Scale/Scope**: 2 módulos nuevos, 2 nodos, 8 módulos del MCP, unas 40 capturas de error mecánicas

## Constitution Check

| Principio | Antes | Después del diseño |
|---|---|---|
| I. Aprobación humana | ✅ | ✅ el plan se aprueba antes de tocar código |
| II. Pipeline modular | ✅ | ✅ mismos nodos, aristas, `PIPELINE_STEPS` y `State` |
| III. Contrato de errores | ✅ | ✅ sin codes nuevos; `ImportToDspace` sigue sin reintento automático. «Retomar» es una acción del operador y nunca reenvía el lote |
| IV. Tests por niveles | ✅ | ✅ unitarios offline; integración solo con permiso |
| V. Servicios encapsulados | ✅ | ✅ el cliente no deja escapar errores de `requests` |
| VI. Trazabilidad | ✅ | ✅ el registro de envío queda en el workspace, con el id del proceso |
| VII. Monolito modular | ✅ | ✅ la plataforma no importa el cliente |
| IX. Configuración por entorno | ✅ | ✅ `DSPACE_*` se lee en el pipeline y en el MCP, y llega por parámetro |

Sin violaciones.

## Decisiones

**D1. Dos módulos en `packages/clients`.**

- `dspace.py`: `DSpaceClient`. Sesión, CSRF, JWT, renovación ante `401` y métodos HTTP. Suma
  métodos públicos para lo que hoy usa funciones privadas: `launch_script`, `get_process`,
  `process_files` y `download_process_file`.
- `dspace_import.py`: `SafImporter`, con `dry_run(batch)` e `import_batch(batch, ...)`, y el registro
  de envío. Expone también `zip_saf` y `wait_for_process`, sin registro, que usa el MCP.

El cliente sigue siendo síncrono sobre `requests`; los nodos lo corren en un hilo, como hoy.

**D2. Traducción del protocolo.** Se reutiliza `packages/clients/http.py`, que suma los errores de red
de `requests`. En DSpace un `404` es `ResourceNotFound`, salvo en las rutas fijas del login, donde
es `ProtocolMismatch`.

**D3. Codes por nodo.** La misma excepción da codes distintos según el nodo, así que hay dos tablas,
`DSPACE_TARGET_CODES` y `DSPACE_DRY_RUN_CODES`:

| Excepción | `ValidateDspaceTarget` | `DryRunImport` |
|---|---|---|
| `ServiceUnavailable`, `ServiceTimeout`, `ServiceFailed` | `DSPACE_UNAVAILABLE` | `DSPACE_UNAVAILABLE` |
| `AuthRejected`, `ServiceNotConfigured` | `DSPACE_AUTH_REJECTED` | `DSPACE_AUTH_REJECTED` |
| `ResourceNotFound` | `DSPACE_COLLECTION_NOT_FOUND` | `DRY_RUN_FAILED` |
| `RequestRejected` | `DSPACE_COLLECTION_INVALID` | `DRY_RUN_FAILED` |
| `ProtocolMismatch` | `DSPACE_UNAVAILABLE` (D9) | `DRY_RUN_FAILED` |

Los dos nodos dejan escapar la excepción y la clasifica su perfil, como en la 018. Un `500` no se
reintenta solo, pero sigue llegando a la revisión, igual que hoy.

`ImportToDspace` no usa tabla: `import_batch` devuelve un resultado y el nodo lo traduce.
`FAILED` da `IMPORT_FAILED` y `UNKNOWN` da `IMPORT_OUTCOME_UNKNOWN`.

**D4. Orden de la importación definitiva.**

1. Buscar el registro del lote. Si existe, ir a D5.
2. Hacer el login y armar el ZIP. Si algo falla, el resultado es `FAILED`: no se envió nada.
3. Crear el registro en modo exclusivo y bajarlo a disco. Si no se puede, `FAILED`.
4. Enviar. Según la respuesta:

   | Respuesta | Resultado | Registro |
   |---|---|---|
   | `AuthRejected`, `RequestRejected`, `ResourceNotFound`, `ProtocolMismatch` | `FAILED` | se borra |
   | `ServiceUnavailable`, `ServiceTimeout`, `ServiceFailed` | `UNKNOWN` | se conserva |
   | Aceptado, pero ilegible o sin id | `UNKNOWN` | se conserva |

5. Guardar el id del proceso en el registro, de forma atómica. Si falla, queda un aviso y sigue.
6. Esperar (D6) y bajar el mapfile (D7).

Armar el ZIP antes del registro elimina el caso de un registro sin envío por un ZIP fallido.

**D5. Lote ya enviado.**

- Con id de proceso y la misma URL de DSpace: login y espera de ese proceso. El resultado es el real.
- Sin id, con otra URL, o con un registro ilegible: `UNKNOWN`, sin consultar.
- Si falla el login o el proceso ya no existe: `UNKNOWN` con el id. Acá nunca es `FAILED`, porque el
  lote sí se envió.

**D6. Espera acotada.**

- Se toleran `ServiceUnavailable` y `ServiceFailed` hasta que venza el plazo. Cualquier otra falla
  da `UNKNOWN` con el id.
- El plazo es de 300 s desde el envío, sin pasar de 345 s desde el inicio de la operación. Las
  consultas usan un timeout corto (5 s de conexión y 10 s de lectura).
- Las descargas posteriores (mapfile y log) usan el mismo timeout corto y no empiezan si ya pasaron
  400 s desde el inicio. Una descarga que no llega cuenta como mapfile faltante (D7).
- Así la operación termina antes de los 420 s del nodo. Si venciera el nodo, el error saldría sin el id
  del proceso y no se cumpliría SC-003.

**D7. Mapfile.** Se escribe de forma atómica en la ruta pedida. No poder listarlo, bajarlo o
escribirlo deja un `WARNING` con el id del proceso y no cambia el resultado. La prueba en seco no lo
descarga ni avisa: no crea ítems.

**D8. «Retomar» en la plataforma.** Se borran `NON_RESUMABLE_NODES` y `NON_RESUMABLE_MESSAGE`.
`orphan_outcome` devuelve solo el mensaje, porque un run huérfano siempre se puede retomar. Los runs
ya cerrados como `failed` no cambian.

**D9. Cambios visibles que no estaban en la spec** (se agregaron a FR-008 y FR-010):

| Caso | Hoy | Con esta spec |
|---|---|---|
| La URL configurada no es la API de DSpace (`404` en el login) | «La colección no existe», con la opción de elegir otra | `DSPACE_UNAVAILABLE`, con el detalle de la URL |
| `405` al consultar la colección | `DSPACE_COLLECTION_INVALID` | `DSPACE_UNAVAILABLE` |
| El login no devuelve el token esperado | El run falla con una excepción | `DSPACE_UNAVAILABLE` en la validación, `DRY_RUN_FAILED` en la prueba en seco e `IMPORT_FAILED` en la importación |
| Una tool del MCP no puede conectarse a DSpace | Excepción sin tratar | `{"error": ...}`, el mismo formato que sus otros errores |

**D10. MCP.**

- Se borra `mcps/dspace_mcp/src/dspace_client.py`. Las tools importan `packages.clients.dspace`.
- `except requests.HTTPError` pasa a `except ServiceError`. Un helper arma el mismo texto que hoy
  (`503 — cuerpo`) si hay status, o el mensaje de la excepción si no lo hay.
- Las tools de importación y exportación usan los métodos públicos de D1, `zip_saf` y
  `wait_for_process`. No usan el registro de envío.
- La imagen se construye desde la raíz del repo y copia solo `packages/__init__.py`,
  `packages/clients` y `src/`. Se ajustan los dos `docker-compose.yml`; el del MCP deja de usar una
  ruta absoluta para su volumen.
- Los nombres y parámetros se comparan con
  [contracts/mcp-tools-baseline.json](./contracts/mcp-tools-baseline.json), generado con el código
  actual (41 tools).

**D11. El pipeline deja `mcps/`.** Sale de la imagen `pipeline`, de su volumen en
`docker-compose.platform.yml` y de `CAPTURED_LOGGERS`. Un test verifica que `packages/` y `apps/` no
lo importen.

`config.DOWNLOADS_DIR` sigue apuntando a `mcps/minio_mcp/Downloads`: solo lo usan los agentes de MinIO y
GitHub, que no corren en el worker. Lo limpia la 023.

## Project Structure

### Documentation (this feature)

```text
specs/020-dspace-import-client/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   ├── dspace-client.md
│   └── mcp-tools-baseline.json
└── checklists/requirements.md
```

### Source Code (repository root)

```text
packages/clients/
├── http.py                      # + errores de red de requests, 404 de recurso
├── dspace.py                    # nuevo
└── dspace_import.py             # nuevo

packages/bulk_import/
├── clients/dspace.py            # nuevo: lee DSPACE_* en cada intento y crea el cliente
├── clients/dspace_import_client.py   # se borra
├── nodes/dspace_target_node.py  # adaptador
├── nodes/import_node.py         # adaptador; ApproveImport y el resumen del lote no cambian
└── errors/{service_codes,classifiers,profiles}.py   # solo lo de DSpace

packages/platform/imports/__init__.py   # D8
apps/worker/{pipeline_runner,tasks}.py  # D8, D11

mcps/dspace_mcp/                 # D10: Dockerfile, requirements.txt, docker-compose.yml, src/
docker-compose.yml, docker-compose.platform.yml, deploy/docker/app.Dockerfile

tests/unit/clients/{test_dspace_client,test_dspace_import}.py   # nuevos
tests/unit/test_dspace_mcp_contract.py                          # nuevo
```

**Structure Decision**: se respeta la estructura de la F3. La carpeta `mcps/dspace_mcp` no se mueve:
es de la 023.

## Tests

| Archivo | Qué verifica |
|---|---|
| `clients/test_dspace_client.py` (absorbe `test_dspace_client_timeout.py`) | Login, renovación ante `401`, traducción de cada status y error de red, timeouts |
| `clients/test_dspace_import.py` | D4 a D7: una fila por respuesta del envío; caída en cada punto y nueva corrida, contando envíos (SC-001); registro viejo sin id; otra URL; corte de red en la espera; mapfile que no baja; plazos con reloj simulado |
| `test_dspace_import_flow.py` | Se conservan los escenarios del grafo; el DSpace simulado pasa a la capa del cliente |
| `errors/test_service_codes.py`, `errors/test_escalation.py`, `errors/test_error_contract.py` | Tablas de D3 y contextos válidos |
| `platform/test_imports_contract.py`, `platform/test_pipeline_events.py` | D8 y D11 |
| `test_dspace_mcp_contract.py` | Tools iguales a la referencia, en un proceso aparte con el `PYTHONPATH` de la imagen; texto de los errores |
| `test_package_boundaries.py` | Nadie en `packages/` ni `apps/` importa `mcps` |

**Test que cambia a propósito:** `test_import_is_never_launched_twice` hoy espera
`IMPORT_OUTCOME_UNKNOWN` en toda segunda corrida. Con D5 espera el resultado real si hay id de
proceso. La condición de un solo envío se mantiene.

**Integración:** se actualizan `clients/test_hung_services.py`, `subgraphs/test_export_subgraph.py` e
`imports/test_import_runner.py` (su caso de N4 pasa a esperar un run retomable). Se corren solo si el
usuario lo pide.

## Orden de trabajo y commits

1. `docs(specs): add spec 020 (DSpace import client)`
2. `feat(clients): add DSpace client and SAF importer`: D1, D2 y D4 a D7, con sus tests. Nadie los usa
   todavía.
3. `refactor(import): use the DSpace client from packages/clients`: nodos, tablas, clasificadores y la
   skill `manejo-errores`.
4. `feat(platform): allow resuming runs interrupted during the DSpace import`: D8. Va después del 3
   porque sin el id guardado no sería útil. Incluye `docs/platform/{importaciones,worker}.md`.
5. `refactor(mcp): use the shared DSpace client`: D10 y D11.
6. `docs: document the DSpace client extraction`: READMEs, `docs/platform/arquitectura.md`, ADR 0005 y
   roadmap.

Los tests unitarios quedan en verde en cada commit. El agente `code-reviewer` revisa con este plan
antes de los commits 3 y 5. Los commits se hacen solo cuando el usuario los pide.

## Riesgos

- **R1. Importación duplicada por perder el registro.** Vive en `work/`, que hoy solo se borra si el
  run termina bien o se cancela. La 043 agregará limpieza por antigüedad: MUST quitarle «Retomar» al
  run cuyo `work/` borre. Se anota en el roadmap.
- **R2. La importación definitiva no tiene prueba automática contra un DSpace real:** `make test-flow`
  rechaza la aprobación. Hace falta una prueba manual en el DSpace local, descrita en
  [quickstart.md](./quickstart.md), con permiso del usuario.
- **R3. Conflictos con la 019 y la 021** en `service_codes.py`, `classifiers.py`, `profiles.py` y los
  README. Los cambios se limitan a los bloques de DSpace.
- **R4. Python 3.11 en el MCP.** `packages/clients` se prueba con 3.12. Se verifica construyendo y
  arrancando la imagen.
- **R5. Lotes que tardan más de 5 minutos** cierran como desconocidos, igual que hoy, y no se pueden
  retomar porque el grafo terminó. El plazo no se cambia en esta spec.

## Complexity Tracking

Sin violaciones que justificar.
