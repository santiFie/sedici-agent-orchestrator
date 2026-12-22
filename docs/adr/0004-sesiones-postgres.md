# ADR 0004: Login local con sesiones opacas en PostgreSQL y RBAC por permisos

- **Estado:** Aceptado
- **Fecha:** 2026-11-30

## Contexto

No hay un IdP institucional (LDAP, SSO) que federar. La app es interna, con roles como catalogador, revisor y admin. Necesita:

- Revocación inmediata de sesiones.
- Streaming SSE autenticado.
- Permisos finos para workflows, HITL y tools del agente.

## Decisión

- **Login local:** Argon2id (`pwdlib`), sin registro público. Las altas se hacen por invitación con un token de un solo uso, y el primer admin se crea por CLI.
- **Sesión opaca:** se guarda el SHA-256 del token en `user_sessions` y se usa una cookie `HttpOnly; SameSite=Lax` (`Secure` en producción).
- **CSRF:** validación de `Origin`/`Referer` en toda request mutante.
- **RBAC:** roles como agrupadores editables de **permisos atómicos** (`admin:*`, `runs:*`, `workflow:*`, `hitl:*`, `tool:*`). El código solo verifica permisos.
- **Identidad lógica** (`users`) separada del método de login (`auth_identities`), para sumar OIDC/LDAP sin migrar usuarios.

## Alternativas consideradas

- **Keycloak:** una JVM más que operar, y un doble punto de administración, sin un IdP que federar.
- **JWT en `localStorage`:** no se puede revocar de inmediato, es vulnerable a XSS y `EventSource` no puede mandar el header `Authorization`.
- **`fastapi-users`:** impone su esquema de tablas, y el RBAC y las invitaciones igual habría que programarlos.

## Consecuencias

- La capa propia es chica y auditable (`packages/platform/auth`, `rbac`).
- `EventSource` autentica sola con la cookie del mismo origen.
- Los clientes fuera del navegador tienen que manejar la cookie y mandar `Origin`.
- El rate limit del login vive en memoria. Si la api escala a varias réplicas, tiene que pasar a Postgres.
- Desactivar a un usuario revoca sus sesiones. Además, el worker recarga los permisos al iniciar cada job.
