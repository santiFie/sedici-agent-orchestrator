# Research: Importación y validación en DSpace

Todo sale de leer el código del repo; no se consultó un DSpace real.

## R1. Biblioteca HTTP

- **Decision**: mantener `requests`, síncrono, dentro de un hilo.
- **Rationale**: es lo acordado en la migración a async para DSpace. El manejo de CSRF, las cookies y
  el envío multipart ya funcionan, y el MCP también es síncrono.
- **Alternatives considered**: `httpx` async, como en la 018. Obliga a volver a validar el login y el
  envío contra un DSpace real, y a convertir las 41 tools del MCP, sin beneficio para el operador.

## R2. Qué excepciones ve el MCP

- **Decision**: un solo cliente que lanza `ServiceError`; las tools cambian su captura.
- **Rationale**: la constitución (V) pide que los clientes no dejen escapar errores del protocolo.
  `ServiceError` ya tiene `http_status` y `detail`, que alcanzan para armar el mismo texto.
- **Alternatives considered**: una capa interna que lance errores de `requests` para el MCP y otra que
  los traduzca para el pipeline. Evita tocar unas 40 capturas, pero deja dos contratos de error.

## R3. Dónde guardar el id del proceso

- **Decision**: en el registro de envío que ya existe.
- **Rationale**: LangGraph descarta lo que devuelve un nodo que no termina, así que el `State` no sirve.
  El registro ya sobrevive a una caída.
- **Alternatives considered**: partir el nodo en dos (descartado en la spec); reutilizar
  `JobRecordStore`, que ignora los errores de escritura y descarta registros viejos. Para jobs
  repetibles está bien, pero acá podría duplicar ítems.

## R4. Cómo distinguir «falló» de «desconocido» al enviar

- **Decision**: solo un rechazo explícito (`4XX`, salvo `408` y `429`) prueba que no hubo efectos.
- **Rationale**: un `5XX` o un corte pueden ocurrir después de que DSpace creó el proceso. Un `401`
  seguido de un login fallido también es seguro: el pedido original se rechazó.
- **Alternatives considered**: tratar `429` como rechazo. Es probable que no tenga efectos, pero la
  clasificación común lo agrupa con los servicios caídos y no hay necesidad de una excepción.

## R5. Fallas durante la espera

- **Decision**: tolerar cortes de red y también los `5XX` hasta el plazo.
- **Rationale**: consultar un proceso no tiene efectos, y rendirse antes obliga al operador a revisar
  DSpace a mano. Hoy el código abandona ante el primer error.
- **Alternatives considered**: tolerar solo lo transitorio según `is_transient`, que excluye el `500`.

## R6. El plazo del nodo puede ocultar el id del proceso

- **Decision**: la operación entera se acota a 345 s de espera, y las descargas no empiezan después de los 400 s, por debajo de los 420 s
  del nodo.
- **Rationale**: hoy un envío lento más 300 s de espera, más una consulta de hasta 65 s, puede superar
  los 420 s. El error del nodo se arma afuera y no conoce el id.
- **Alternatives considered**: subir el plazo del nodo (la spec lo mantiene); buscar el registro desde
  el clasificador, que tendría que leer y calcular el hash del SAF.

## R7. Seguridad de «Retomar»

- **Decision**: habilitarlo siempre y dejar la protección en el cliente.
- **Rationale**: el nodo ya decide según el registro, incluso si el tramo anterior seguía vivo: la
  creación exclusiva del archivo impide dos envíos.
- **Alternatives considered**: que la plataforma lea el registro para decidir. Acopla la plataforma al
  formato de un archivo del pipeline.

## R8. Dependencias de la imagen del MCP

- **Decision**: sumar `httpx`, `minio` y `pydantic` a su `requirements.txt`.
- **Rationale**: `packages/clients/__init__.py` importa `transient.py`, que los necesita. Son
  livianas y no arrastran nada del pipeline.
- **Alternatives considered**: hacer perezosos los imports de `transient.py`. Toca código común con la
  019 y la 022 para ahorrar poco.
