# Integración de la Plataforma — `tests/integration/platform/`

[← Volver a Arquitectura de Integración](../README.md)

---

## 🎯 Propósito

Prueban la plataforma **de punta a punta contra el stack real**: la api por HTTP, PostgreSQL, la cola de Procrastinate y el worker. A diferencia de los unitarios, acá un run de diagnóstico se encola de verdad, lo ejecuta el worker y sus eventos llegan por SSE.

## ⚙️ Requisitos

```bash
make platform-up                 # postgres + migrate + api + worker (docker-compose.platform.yml)
make platform-create-admin-dev   # admin de desarrollo con las credenciales de .env.example
```

Si la api no responde en `APP_TEST_BASE_URL` (por defecto `http://localhost:8010`), todos los tests se marcan como `skipped`.

## 🔍 Qué se evalúa

| Archivo | Qué cubre |
|---|---|
| `test_platform_auth.py` | CSRF sin `Origin` → 403; mensaje genérico ante credenciales inválidas; logout revoca la cookie; el link de invitación es de un solo uso; un catalogador no administra; desactivar a un usuario revoca sus sesiones; un admin no puede quitarse a sí mismo la administración |
| `test_platform_runs.py` | Run de diagnóstico completo por SSE (ids crecientes y sin duplicados, 3 eventos `progress`, `close` final) y replay con `Last-Event-ID`; run fallido con evento `error`; cada usuario ve solo sus runs (404 para los ajenos); lanzar un run exige `runs:diagnostic.run` |

## 🧩 Fixtures (`conftest.py`)

- `admin`: cliente HTTP con la sesión del admin de desarrollo.
- `invite_user(*roles)`: crea un usuario con email aleatorio (`it-xxxx@sedici.test`), completa su invitación por `/set-password` e inicia sesión. Devuelve `(cliente, email, contraseña)`.
- `new_client()`: cliente HTTP independiente (cookies propias) que siempre manda el header `Origin`.

## 🚀 Cómo ejecutar

```bash
pytest tests/integration/platform -q -m integration
```

El compose de desarrollo sube el límite de logins por IP a 120 por minuto, porque los tests inician muchas sesiones desde la misma IP (el gateway de Docker).
