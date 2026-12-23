# Runs, eventos y streaming en vivo (SSE)

[← Índice](README.md)

Este es el **contrato que reutilizan todas las fases**: el diagnóstico, el pipeline de importación (fase 2) y los runs que lance el agente (fase 4) se modelan como runs con eventos.

## 1. Modelo de datos

```mermaid
erDiagram
  users ||--o{ runs : "created_by"
  runs ||--o{ run_events : "run_id"
  runs {
    uuid id PK
    string kind "diagnostic | bulk_import (fase 2)"
    string status "queued | running | waiting_approval | succeeded | failed | cancelled | interrupted"
    uuid created_by FK
    jsonb input "parámetros del run"
    text error "mensaje si falló"
    string thread_id "thread de LangGraph (= id del run)"
    string current_node "último nodo que empezó (importaciones)"
    bool resumable "se puede «Retomar»"
    timestamptz created_at
    timestamptz started_at
    timestamptz finished_at
  }
  run_events {
    bigint id PK "global y creciente: es el id SSE"
    uuid run_id FK
    string type "status | log | progress | result | error"
    jsonb payload
    timestamptz created_at
  }
```

### Estados de un run (`RunStatus`)

```mermaid
stateDiagram-v2
  [*] --> queued: create_run (api)
  queued --> running: mark_running (worker)
  running --> waiting_approval: mark_waiting (interrupt() HITL)
  waiting_approval --> queued: requeue (alguien respondió)
  waiting_approval --> cancelled: cancel_run
  running --> succeeded: finish_run
  running --> failed: fail_run
  running --> cancelled: cancel_run (rechazo en un HITL)
  running --> interrupted: interrupt_run (worker sin heartbeat)
  failed --> queued: requeue («Retomar», si resumable)
  interrupted --> queued: requeue («Retomar»)
  queued --> failed: no se pudo encolar / usuario inactivo
  queued --> interrupted: interrupt_run (el worker murió antes de empezar)
  succeeded --> [*]
  cancelled --> [*]
```

`succeeded`, `failed`, `cancelled` e `interrupted` son **terminales** (`RunStatus.is_terminal`): cuando el run llega a uno de ellos, el stream SSE se cierra. Un run `failed` o `interrupted` con `resumable = true` puede volver a `queued` con «Retomar». Los estados de una importación están detallados en [importaciones.md](importaciones.md) §5.

### Tipos de evento (`RunEventType`)

| Tipo | Payload | Cuándo |
|---|---|---|
| `status` | `{"status": "<RunStatus>"}` | Cada cambio de estado, emitido automáticamente por `mark_running`/`finish_run`/`fail_run` |
| `log` | `{"message": "..."}` | Mensajes informativos |
| `progress` | `{"step": n, "total": m, "message": "..."}` | Avance medible; la web lo muestra como barra |
| `result` | datos libres | Resultado final (antes del `status: succeeded`) |
| `error` | `{"message": "..."}` | Error terminal (antes del `status: failed`) |
| `approval` | `{"approval_id", "kind", "title"}` | El grafo se pausó en un HITL (la página del run muestra el enlace a la solicitud) |

Los `progress` de una importación agregan `node`, `phase` y `duration_ms` (y `node_error` si corresponde); `step` es `null` para los nodos que no están en `PIPELINE_STEPS`, que no mueven la barra de progreso. Los `log` copiados de `packages/bulk_import` agregan `level` y `logger`.

## 2. Escritura: `packages/platform/runs/service.py`

| Función | Efecto |
|---|---|
| `create_run(session, kind, created_by, input)` | `INSERT runs` con `queued` + evento `status` |
| `mark_running(session, run)` | `started_at`, `running` + evento |
| `append_event(session, run_id, type, payload)` | `INSERT run_events` **+ `pg_notify('run_events', run_id)`** |
| `finish_run(session, run, result)` | evento `result` (opcional) + `finished_at`, `succeeded` + evento |
| `fail_run(session, run, message)` | `error`, `finished_at` + evento `error` + `failed` + evento |

**Por qué el NOTIFY va en la misma transacción que el INSERT:** PostgreSQL entrega las notificaciones **recién al hacer commit**, y solo si la transacción se confirma. Por eso, cuando un cliente recibe el aviso, el evento ya se puede leer. Y si la transacción se revierte, nadie recibe un aviso de un evento que no existe.

El payload del NOTIFY es **solo el `run_id`**: el contenido se lee de la tabla. Así se evita el límite de 8 KB de NOTIFY, y la tabla sigue siendo la única fuente de verdad.

## 3. Lectura en vivo: el algoritmo SSE (`apps/api/sse.py`)

`stream_run_events(run_id, after_id, render)` es un generador async que usan dos endpoints:

| Endpoint | Formato de cada mensaje | Para |
|---|---|---|
| `GET /api/runs/{id}/events` | `event: <tipo>` + `data: <RunEventOut JSON>` | Clientes JSON |
| `GET /runs/{id}/stream` | `event: run-event` / `run-status` / `run-progress` + `data: <HTML>` | La página de detalle (HTMX) |

Los dos comparten el algoritmo. Solo cambia la función `render`, que traduce un `RunEvent` a mensajes SSE.

```mermaid
flowchart TD
  A[Abrir conexión psycopg dedicada<br/>LISTEN run_events] --> B[Leer run y luego eventos con id > cursor]
  B --> C{¿run existe?}
  C -- no --> X[event: close 'not_found']
  C -- sí --> D[Enviar cada evento con id: run_events.id<br/>cursor = último id]
  D --> E{¿estado terminal?}
  E -- sí --> Y[event: close '&lt;estado&gt;'<br/>fin del stream]
  E -- no --> F[Esperar NOTIFY de este run<br/>máx. 15 s]
  F -- llegó --> B
  F -- timeout --> G[enviar ': ping'] --> B
```

Detalles que evitan perder o duplicar eventos:

1. **LISTEN antes de leer.** Si se leyera primero y después se hiciera `LISTEN`, un evento confirmado entre medio no generaría aviso y el stream se quedaría esperando.
2. **Primero el estado del run, después los eventos.** Si el run ya está terminado, su evento final ya está confirmado (se escribió en la misma transacción que el cambio de estado), así que entra en la lectura de eventos. Con el orden inverso se podría cerrar el stream sin mandar el último evento.
3. **El cursor es `run_events.id`**: global, creciente y único. Cada mensaje SSE lleva `id: <run_events.id>`.
4. **Heartbeat:** cada 15 s sin novedades se manda el comentario `: ping`, para que proxies y navegadores no corten una conexión inactiva.
5. **Conexión dedicada:** `LISTEN` necesita una conexión fija en autocommit, por eso no se usa el pool de SQLAlchemy. Cada stream abierto usa una conexión de Postgres mientras dure.
6. La sesión de base del request se cierra **antes** de empezar el stream. Las lecturas del loop usan sesiones cortas propias.

### Reconexión

El cursor inicial es el **mayor** entre:

- El header `Last-Event-ID`, que el navegador manda solo cuando `EventSource` se reconecta después de un corte de red.
- El parámetro `?after=<id>`, que la página pone con el último evento que ya renderizó en el HTML.

```mermaid
sequenceDiagram
  participant B as Navegador
  participant A as api
  B->>A: GET /runs/X (HTML con eventos 1..28)
  B->>A: GET /runs/X/stream?after=28
  A-->>B: id: 29, id: 30 ...
  Note over B,A: se corta la red
  B->>A: GET /runs/X/stream?after=28<br/>Last-Event-ID: 30
  A-->>B: id: 31 ... (cursor = max(28, 30))
```

Si HTMX recrea el `EventSource` desde cero (lo hace cuando la conexión queda `CLOSED`), el pedido no lleva `Last-Event-ID` y el servidor reenvía desde `after`. Para que no se dupliquen eventos en pantalla, `apps/web/static/js/app.js` descarta los mensajes con un id que ese elemento ya mostró (evento `htmx:sseBeforeMessage`).

### Recargar la página no pierde nada

La página de detalle se renderiza en el servidor con **todos** los eventos existentes, y el stream continúa desde el último. Recargar en cualquier momento muestra el historial completo y retoma el vivo. Cuando llega `event: close`, la página se recarga una vez para mostrar los datos finales (fecha de fin, error).

## 4. Cómo consumir el stream desde un cliente propio

```bash
curl -N -b cookies.txt "localhost:8010/api/runs/<id>/events"
curl -N -b cookies.txt -H "Last-Event-ID: 12" "localhost:8010/api/runs/<id>/events"   # replay desde 13
```

```python
with httpx.Client(cookies=...) as client, client.stream("GET", f"/api/runs/{run_id}/events") as response:
    for line in response.iter_lines():
        ...  # ver read_sse() en tests/integration/platform/test_platform_runs.py
```

## 5. Costos y límites

- **Una conexión de Postgres por stream abierto**, además del pool. Para uso interno (decenas de pestañas abiertas) no es un problema. Si hiciera falta escalar, un único `LISTEN` por proceso que reparta los avisos a los streams en memoria reduce la cantidad de conexiones a una por réplica.
- **`run_events` crece sin límite:** falta definir una política de retención (por ejemplo, borrar los eventos de runs terminados hace más de N meses), junto con la de checkpoints de la fase 2.
