# ADR 0003: Procrastinate como cola de jobs del worker

- **Estado:** Aceptado
- **Fecha:** 2026-11-30

## Contexto

Los runs largos (el pipeline, que puede tardar minutos u horas y pausar en HITL) no pueden correr dentro de la request HTTP ni dentro del proceso de la api. Hace falta una cola de jobs que cumpla estas condiciones:

- Durable.
- Con soporte async nativo.
- Con locks por run.
- Sin agregar otra pieza de infraestructura.

## Decisión

Se usa **Procrastinate**: cola sobre PostgreSQL con `LISTEN/NOTIFY` y `FOR UPDATE SKIP LOCKED`.

- Sus tablas viven en el schema `procrastinate` de la misma base, aplicadas por la migración `0002`.
- La api encola por nombre de tarea, y el worker (`apps/worker`) las ejecuta.
- El estado de negocio de cada run (`runs`, `run_events`) es nuestro y es independiente del estado del job.

## Alternativas consideradas

- **Celery + Redis:** maduro, pero su async es incómodo y suma Redis (otro servicio que respaldar y monitorear).
- **Dramatiq / arq:** arq está en modo mantenimiento, y Dramatiq también necesita un broker aparte.
- **Ejecutar en la api con `BackgroundTasks`:** un deploy corta los runs, y el trabajo pesado degrada la api.

## Consecuencias

- Una sola base para respaldar. Los jobs y los datos de la app se pueden escribir de forma coherente.
- Para volúmenes institucionales (cientos o miles de runs por día) sobra capacidad. No serviría para decenas de miles de mensajes por segundo.
- Las actualizaciones de Procrastinate traen migraciones SQL que hay que incorporar a Alembic (ver `docs/platform/base-de-datos.md`).
- Si un worker muere en medio de un job, el run queda `running`. Hace falta una tarea de recuperación, prevista para la fase 2.
