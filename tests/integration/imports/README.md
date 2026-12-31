# Runner de importaciones (integración)

Tests de `apps/worker/pipeline_runner.py` contra el **PostgreSQL real** de la plataforma, con un grafo de prueba que tiene la forma del pipeline: un subgrafo con un HITL (`approve_import`), un nodo `ImportToDspace` y un cierre que fija `pipeline_status`. No usan LLMs, DSpace, el deduplicador, la api ni el worker.

Cubren lo que no se puede probar sin base:

- **Checkpointer en el schema `langgraph`:** cada tramo corre con su propio pool y grafo compilado, como un job distinto.
- **Pausa dentro de un subgrafo:** el run pasa a `waiting_approval` y se crea una fila en `approval_requests`, con el permiso `hitl:approve_import`.
- **Reanudación:** responder la solicitud y correr otro tramo lleva el run a `succeeded`, y `work/` se borra.
- **Rechazo:** la opción `reject` termina el run en `cancelled`.
- **«Retomar»:** una falla deja el run `failed` y `resumable`, sin solicitudes fantasma (N1), y se puede retomar desde el último checkpoint.
- **Falla dentro de `ImportToDspace`:** el run también queda retomable, conserva `work/` (donde está el registro de envío) y, al retomarlo, termina.
- **Run cerrado por otro proceso:** si `detect_orphan_runs` marca el run mientras el tramo sigue vivo, el tramo no pisa ese estado y «Retomar» continúa desde el checkpoint.

## Cómo correrlos

```bash
docker compose -f docker-compose.platform.yml up -d postgres
make platform-migrate
pytest tests/integration/imports -m integration -v
```

Si la base no responde o no tiene la tabla `app.approval_requests`, los tests se saltean.
