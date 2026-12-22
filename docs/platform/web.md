# Frontend web (`apps/web`): Jinja + HTMX

[← Índice](README.md)

El frontend se renderiza **en el servidor** con Jinja2. Las partes dinámicas (progreso en vivo, redirecciones tras acciones) se resuelven con **HTMX** y su extensión SSE. No hay build, Node ni framework de cliente. Las razones están en el [ADR 0002](../adr/0002-jinja-htmx.md).

## 1. Estructura

```
apps/web/
  rendering.py          Jinja2Templates + filtros + render()/render_fragment()
  hitl_forms.py         campos de formulario desde el JSON Schema de un HITL + markdown sin HTML
  views/
    __init__.py         router que agrupa todas las vistas (lo monta apps/api/main.py)
    common.py           safe_next() y redirect() (Post/Redirect/Get, compatible con HTMX)
    auth.py             /login, /logout, /set-password
    account.py          /account/password
    home.py             /
    runs.py             /runs, /runs/diagnostic, /runs/{id}, /runs/{id}/stream (SSE HTML)
    imports.py          /imports/new, /imports, /runs/{id}/cancel, /runs/{id}/resume
    approvals.py        /approvals (bandeja), /approvals/{id} (vista genérica de un HITL)
    admin.py            /admin/users..., /admin/audit
  templates/
    base.html           layout: barra superior según permisos, carga de CSS/JS
    partials/           fragmentos reutilizables (también se envían por SSE)
    auth/ account/ runs/ admin/ errors/   páginas
  static/
    css/app.css         estilos con tokens en :root y modo oscuro
    js/app.js           ~40 líneas: deduplicación SSE, recarga al cerrar, botón copiar
    vendor/             htmx-2.0.11.min.js, htmx-ext-sse-2.2.4.js (versiones fijas)
```

## 2. Cómo se arma una página

1. La vista (por ejemplo `views/runs.py::runs_list`) recibe la request y sus dependencias (`get_db`, `get_current_user` o `require_permission`).
2. Llama a un **flujo** de `apps/api/flows.py`, el mismo que usa la API JSON.
3. Responde con `render(request, "runs/list.html", {...})`.

`render()` agrega al contexto:

- `current_user`: el `CurrentUser`, tomado de `request.state`, o `None`.
- `request`, para que el template conozca la ruta actual.
- `P`, el módulo de permisos: `{% if current_user.has_permission(P.RUNS_DIAGNOSTIC_RUN) %}`.

Filtros disponibles: `dt` (fecha local legible), `status_label` (estado de un run en español), `approval_status_label`, `md` (markdown sin HTML, ver [hitl.md](hitl.md)) y `filesize`. Global `form_fields(schema)`: campos de un formulario HITL.

## 3. Formularios y redirecciones

- Los formularios son **POST HTML normales**: funcionan sin JavaScript.
- Si salen bien, se responde con una **redirección 303** (patrón Post/Redirect/Get), así recargar no reenvía el formulario.
- Si falla un `FlowError`, se vuelve a renderizar la misma página con el mensaje (`partials/flash.html`) y el código HTTP del error.
- `views/common.redirect()` detecta si la request vino de HTMX (`HX-Request`) y, en ese caso, responde `204` + `HX-Redirect`, que es lo que HTMX entiende.
- Si falta la sesión, el handler global redirige a `/login?next=<ruta>`. El `next` se valida con `safe_next()`, que solo acepta rutas locales, para evitar redirecciones abiertas.
- La protección CSRF no necesita tokens en los formularios: el navegador manda `Origin` en cada POST y el middleware lo valida (ver [api.md](api.md) §3.1).

## 4. Progreso en vivo con HTMX + SSE

`templates/runs/detail.html`:

```html
<div hx-ext="sse" sse-connect="/runs/{{ run.id }}/stream?after={{ last_event_id }}" sse-close="close">
  <span sse-swap="run-status"   hx-swap="innerHTML" data-sse-after="{{ last_event_id }}">...</span>
  <div  sse-swap="run-progress" hx-swap="innerHTML" data-sse-after="{{ last_event_id }}">...</div>
  <ol   sse-swap="run-event"    hx-swap="beforeend" data-sse-after="{{ last_event_id }}">...</ol>
</div>
```

| Atributo | Efecto |
|---|---|
| `hx-ext="sse"` + `sse-connect` | Abre un `EventSource` a la URL (solo si el run no terminó) |
| `sse-swap="run-event"` | Cuando llega un mensaje `event: run-event`, inserta su `data` (HTML) en el elemento |
| `hx-swap="beforeend"` / `innerHTML` | Agrega al final de la lista / reemplaza el contenido |
| `sse-close="close"` | Al recibir `event: close`, cierra la conexión |
| `data-sse-after` | Último id mostrado; lo usa `app.js` para descartar duplicados |

Del lado del servidor, `views/runs.py::_render_html` convierte cada `RunEvent` en uno o más mensajes, renderizando los **mismos parciales** que usa la página inicial (`partials/run_event.html`, `run_status.html`, `run_progress.html`). Así el HTML inicial y el que llega en vivo son idénticos.

El algoritmo del stream (replay, reconexión, heartbeat) está en [runs-y-eventos.md](runs-y-eventos.md).

## 5. Estilos

- `static/css/app.css` define los colores como variables en `:root` y los redefine en `@media (prefers-color-scheme: dark)`.
- Componentes: `.card`, `.btn`, `.btn-primary`, `.alert-*`, `.badge-<estado>`, `.progress`, `.form`, `.table-wrap`.
- Es *responsive*: por debajo de 640 px los eventos y metadatos pasan a una columna, y las tablas tienen scroll horizontal propio.

## 6. Actualizar HTMX

Los archivos están en `static/vendor/` con la versión en el nombre, para que cachear o actualizar sea explícito.

| Archivo | Origen | SHA-384 |
|---|---|---|
| `htmx-2.0.11.min.js` | `https://cdn.jsdelivr.net/npm/htmx.org@2.0.11/dist/htmx.min.js` | `d8e6adcd0cb51fe65dfc822b8ebd5372e0c6a8b5de1e16e8a00c8963529d40c2a7af82d9db6937d4604b7582879958e0` |
| `htmx-ext-sse-2.2.4.js` | `https://cdn.jsdelivr.net/npm/htmx-ext-sse@2.2.4/dist/sse.js` | `400f705ea7b1870cd74ee4efb85e503fcda975d9b7476872f355335e2ee2a0d4ea345d9bef98659244868da7e88612f7` |

Para actualizar:

1. Descargar la versión nueva con el nombre versionado.
2. Verificar el hash con `sha384sum`.
3. Cambiar las referencias en `templates/base.html` y en `tests/unit/platform/test_web_pages.py`.
4. Borrar el archivo viejo.

> HTMX 4.x ya existe, pero la extensión SSE 2.x está escrita para HTMX 2.x. Migrar implica actualizar las dos piezas juntas y revisar los atributos `sse-*`.

## 7. ¿Cuándo sumar una isla React?

La regla es **Jinja primero**. Una vista justifica una isla React (ver `docs/architecture/frontend.md` §6) solo si cumple las dos condiciones:

- Mantiene **mucho estado en el cliente** que cambia sin ir al servidor, como editar celdas de un CSV de deduplicación con deshacer o comparar registros lado a lado.
- Ese estado **no se puede expresar** con formularios + parciales HTMX sin multiplicar endpoints.

Candidatas previstas: el editor de revisión de deduplicación (HITL de la fase 2) y, quizás, el chat del agente (fase 4), aunque el chat también se puede resolver con SSE + HTMX. Si se suma una isla:

1. Montarla en un `<div id="...">` de un template Jinja.
2. Pasarle el estado inicial como JSON embebido en el template.
3. Que haga un único POST al confirmar.
4. Compilarla con Vite a `static/islands/`. Esto agrega Node solo para ese build.
