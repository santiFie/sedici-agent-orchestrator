# ADR 0005: el pipeline corre en proceso en un worker propio, con pausas HITL por jobs

- **Estado:** Aceptado
- **Fecha:** 2026-12-01
- **Fase:** 2 (pipeline como run)

## Contexto

La plataforma (fase 1) tiene runs con eventos y streaming SSE, pero el pipeline de importación (`core/`) solo corría con `langgraph dev`. Había que ejecutarlo desde la web con varios usuarios, sobrevivir a reinicios y resolver sus HITL (`interrupt()`) desde una bandeja, sin agrandar el stack ni modificar la estructura de `core`.

## Decisión

1. **El grafo corre en proceso** dentro de un worker de Procrastinate: `create_graph(AsyncPostgresSaver)` y `astream(...)`.
2. **Dos imágenes:** la imagen 1 (`api` + worker liviano, sin `core`) y la imagen 2 (`worker-pipeline`, con `core`, `mcps` y las dependencias del pipeline, torch para CPU). Comparten PostgreSQL y el volumen `/data`. **Actualización (spec 020):** la imagen 2 ya no lleva `mcps`; el pipeline usa el cliente de DSpace de `packages/clients`.
3. **Checkpointer en PostgreSQL**, schema `langgraph`, con las tablas creadas por una migración de Alembic (fuera de transacción, porque `setup()` usa `CREATE INDEX CONCURRENTLY`). `thread_id = run.id`.
4. **El job termina en cada pausa.** El worker registra las preguntas en `approval_requests`, pone el run en `waiting_approval` y libera el slot; responder encola otro job que reanuda con `Command(resume={interrupt_id: respuesta})`. Las pausas se detectan en el stream (namespace raíz), nunca en el snapshot después de un error.
5. **Archivos en un volumen compartido** montado en la misma ruta en todos los procesos, detrás de una interfaz `ArtifactStore`.

## Alternativas consideradas

- **LangGraph Server** (la api o el worker hablan por HTTP con un servidor de LangGraph): trae la API de threads e interrupts hecha y Studio vería los runs, pero el servidor productivo autohospedado suma Redis y su propio Postgres, tiene condiciones de licencia propias y crearía dos fuentes de verdad del estado de un run.
- **El job espera la respuesta** (`LISTEN` hasta que alguien responda): un solo job por run, pero ocupa un slot durante horas o días y un reinicio mata la espera. Con concurrencia 1, un HITL pendiente bloquearía todas las importaciones.
- **Una sola imagen:** más simple, pero la api cargaría varios GB que no usa.
- **S3 ya:** es el destino (fase 5), pero obligaría a sincronizar el workspace en cada pausa y las rutas del checkpoint dejarían de valer.

## Consecuencias

- La api no puede importar `core`: valida los CSV con reglas compartidas sin pandas (`packages/csv_rules`) y encola las tareas del pipeline por nombre. Un test verifica el límite entre imágenes.
- Un run son varios jobs encadenados con el lock `run:{id}`.
- `ImportToDspace` no es idempotente: un run que muere ahí no se retoma (hay que verificar en DSpace). Partir el nodo en «lanzar» y «esperar» queda pendiente.
  **Actualización (spec 020):** ya se puede retomar sin partir el nodo. Si el lote se había enviado, no lo reenvía: espera el mismo proceso de DSpace.
- Solo funciona en un host (o con un volumen de red) hasta pasar a S3.
- `make up` y `langgraph dev` siguen igual: los threads de la plataforma no se ven en Studio.
