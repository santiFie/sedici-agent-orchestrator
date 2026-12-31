# `packages/clients`

Clientes de los servicios externos: crosswalk, deduplicador, DSpace, MinIO, extractor de
metadatos y proveedores de enriquecimiento. Los clientes se extraen de
`packages/bulk_import/clients/` en las specs 018–022; la base está en la spec 017.

## Módulos

| Módulo | Contenido | Spec |
|---|---|---|
| `errors.py` | Jerarquía de excepciones de negocio (`ServiceError` y subclases) | 017, 018 |
| `transient.py` | `is_transient`: qué se reintenta | 017 |
| `http.py` | `error_for_response` y `network_errors`: traducción de respuestas HTTP y errores de red de `httpx` | 018 |
| `jwt_rest.py` | `JwtRestClient`: login JWT (uno solo, la primera vez que se usa) y timeouts por request | 018 |
| `job_record.py` | Registro de jobs en disco para retomarlos (H7) | 018 |
| `crosswalk.py` | `CrosswalkClient` y `CrosswalkRunner` | 018 |
| `deduplicator.py` | `DeduplicatorClient` e interpretación de sus rechazos (`as_data_rejection`) | 018 |
| `aira.py` | `AiraClient` (`/enrich` y `/resolve`) y `AiraEnricher`: datos confirmados por DOI o ISBN, y sugerencias por título | 019 |

Los clientes reciben la URL y las credenciales como parámetros: no leen configuración. El
pipeline crea los de crosswalk y deduplicación con las fábricas de `packages/bulk_import/clients/backend.py`.

## Frontera

Este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`, `packages.platform`
ni `apps`. Puede importar la biblioteca estándar, librerías de terceros y `packages.csv_rules`.
El pipeline, el MCP de DSpace y la app importan este paquete, nunca al revés. Lo verifica
`tests/unit/test_package_boundaries.py`.

## Errores

Un cliente no deja escapar errores de protocolo (`httpx.HTTPStatusError`,
`requests.HTTPError`, `S3Error`…): los traduce a una excepción de `errors.py`, con `service`,
`http_status`, `job_id` y `detail`. El mensaje está en español y nombra el servicio.

| Excepción | Transitoria | Cuándo |
|---|---|---|
| `ServiceUnavailable` | sí | Sin conexión, error de red, 408, 429, 502, 503, 504 |
| `ServiceTimeout` | sí | Timeout de conexión o de lectura de un request |
| `JobTimedOut` | no | El job no terminó dentro del plazo del cliente (`job_cancelled` dice si se pidió cancelarlo) |
| `AuthRejected` | no | 401, 403 |
| `ServiceNotConfigured` | no | Falta la URL o las credenciales del servicio |
| `RequestRejected` | no | Otro 4XX sobre el pedido |
| `DataRejected` | no | Un `RequestRejected` que señala un dato de entrada (`file`, `row`, `field`, `backend_message`) |
| `ResourceNotFound` | no | No existe lo que se pidió (colección, bucket, objeto) |
| `ProtocolMismatch` | no | La API no es la esperada (ruta fija con 404, 405, respuesta sin un campo) |
| `ServiceFailed` | no | 500, job `FAILED` o `CANCELLED` |

`is_transient` (`transient.py`) decide qué se reintenta: las excepciones de `errors.py` por su
marca `transient`, y los errores de librería con el mismo criterio.

### Agregar una excepción

1. Definirla en `errors.py`, heredando de la clase cuyo significado amplía, y sumarla a
   `__all__`.
2. Darle un code del catálogo en la tabla de cada servicio que la lanza
   (`packages/bulk_import/errors/service_codes.py`). Si el code no existe, agregarlo a
   `packages/bulk_import/errors/catalog.py`.

`tests/unit/errors/test_service_codes.py` falla si una excepción pública de este paquete o de
`packages/transforms` no está en ninguna tabla.
