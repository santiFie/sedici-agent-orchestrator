# Pruebas Unitarias de la Plataforma — `tests/unit/platform/`

[← Volver a Pruebas Unitarias](../README.md)

---

## 🎯 Propósito

Verifican la plataforma web (`apps/` + `packages/platform/` + `packages/csv_rules/`) **sin base de datos, sin Docker y sin red**. La app FastAPI se crea con `create_app()` y se ejercita con `TestClient`, sin ejecutar su `lifespan`: no se abre el pool de Procrastinate. La sesión de base y el usuario actual se reemplazan con `app.dependency_overrides`. Si una vista intenta usar la base, el test falla con un mensaje explícito.

## 🔍 Qué se evalúa

| Archivo | Qué cubre |
|---|---|
| `test_passwords.py` | Hash Argon2id, verificación *dummy* cuando la cuenta no existe, política de contraseñas, tokens opacos y su SHA-256 |
| `test_throttle.py` | Límite de intentos de login por IP (ventana de 60 s) y bloqueo exponencial por cuenta |
| `test_origin_middleware.py` | Protección CSRF: las requests mutantes exigen `Origin`/`Referer` permitido; las seguras pasan |
| `test_sse.py` | Formato de mensajes SSE (multilínea, `id`, `event`) y cálculo del cursor de replay |
| `test_permissions.py` | Taxonomía del catálogo de permisos, roles de sistema y `require_permission` (401/403/200; se chequean permisos, no nombres de rol); permisos `hitl:*` vigentes y mapeo de cada `kind` (los retirados quedan reservados a administradores) |
| `test_web_pages.py` | Páginas Jinja: login, redirección a `/login` (también con HTMX), errores HTML vs. JSON, navegación según permisos, estáticos vendorizados y `safe_next` contra redirecciones abiertas; bitácora del run con eventos `recovery` y `node_error` estructurado o de texto |
| `test_pipeline_events.py` | Traducción del stream del grafo a eventos: nodos hoja, fase por namespace, paso `n/16`, `node_error` estructurado (`code`, `category`, `message`, sin `context`), interrupts solo del namespace raíz y tope de logs copiados. Eventos `recovery`: sin `reported`, agrupados, sin ids repetidos. `SegmentTracker`: el `error_handler` como fin del nodo que falló, `failed_node`, duración, tope de eventos y aviso de omitidos |
| `test_imports_contract.py` | Parámetros de una importación, input del grafo (rutas de `work/` y `artifacts/`) y traducción del estado final a `succeeded`/`cancelled`/`failed`; qué se hace con un run huérfano según su estado, también en `ImportToDspace` |
| `test_csv_rules.py` | Reglas compartidas de los CSV de entrada (título/DOI, título e identificador SEDICI, archivos vacíos o no UTF-8) |
| `test_artifacts.py` | `ArtifactStore`: subida por bloques con límite, nombres seguros, lista de artefactos, SAF comprimido y borrado de `work/` |
| `test_hitl_forms.py` | Formularios de los HITL **reales** de `packages/bulk_import` (falla si un campo no tiene widget), mapeo de cada `kind` a su permiso, conversión y validación de respuestas, markdown sin HTML |
| `test_import_pages.py` | Formulario de importación, navegación de Importar/Bandeja y vista genérica de un HITL (evidencia, un formulario por opción, subida de archivo) |
| `test_image_boundary.py` | La api y el worker liviano (imagen 1) no importan `packages/bulk_import` ni las tareas del pipeline |
| `test_migrations.py` | Estructura de las migraciones `0005` y `0006` (sin base): cadena de revisiones y códigos de permisos y kinds literales, sin depender del catálogo vivo |

## 🧩 Fixtures (`conftest.py`)

- `app` / `client`: la app sin base de datos y un `TestClient` que manda el header `Origin` permitido y no sigue redirecciones.
- `make_user(*permisos, roles=())`: crea un `CurrentUser`.
- `login_as(usuario | None)`: simula la sesión. Igual que en producción, deja el usuario en `request.state`, de donde lo leen los templates.

## 🚀 Cómo ejecutar

```bash
pytest tests/unit/platform -q
```

La documentación de la plataforma está en `docs/platform/` del repositorio.
