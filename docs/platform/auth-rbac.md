# Autenticación, sesiones y permisos

[← Índice](README.md)

Esta es la implementación del diseño de `docs/architecture/auth.md`: login local con sesiones opacas en PostgreSQL y RBAC con permisos atómicos, sin IdP externo. Código: `packages/platform/auth/` y `packages/platform/rbac/`.

## 1. Modelo

```mermaid
erDiagram
  users ||--o{ auth_identities : "métodos de login"
  users ||--o{ user_sessions : "sesiones"
  users ||--o{ auth_action_tokens : "invitaciones / reseteo"
  users }o--o{ roles : user_roles
  roles }o--o{ permissions : role_permissions
```

- **`users`** es la identidad lógica. **`auth_identities`** es cómo se autentica: hoy `provider='local'` con hash Argon2id. Un IdP futuro (OIDC, LDAP) sería otra fila con otro `provider`, sin tocar usuarios, roles ni historial.
- **`user_sessions`** guarda el **SHA-256** del token. El token crudo vive solo en la cookie: una copia filtrada de la tabla no sirve para entrar.
- **`auth_action_tokens`** son tokens de un solo uso (`invite`, `password_reset`), también guardados como hash.

## 2. Sesión

| Aspecto | Implementación |
|---|---|
| Token | `secrets.token_urlsafe(32)`; en la base `sha256(token)` |
| Cookie | `session_id`; `HttpOnly`; `SameSite=Lax`; `Path=/`; `Secure` si `APP_SESSION_COOKIE_SECURE=true` (obligatorio detrás de HTTPS) |
| Duración | `APP_SESSION_TTL_HOURS` (8 h) |
| Validación | En cada request: sesión existente, no revocada, no vencida y usuario activo |
| Revocación | Logout (esa sesión), cambio o definición de contraseña (todas), desactivación del usuario (todas) |
| SSE | `EventSource` manda la cookie sola (mismo origen), así que no hacen falta tokens en la URL |

## 3. Login y protección contra fuerza bruta

`flows.login` (`apps/api/flows.py`):

1. **Throttle** (`packages/platform/auth/throttle.py`), antes de verificar nada:
   - **Por IP:** hasta `APP_LOGIN_MAX_ATTEMPTS_PER_IP_PER_MINUTE` intentos por minuto. Si se supera, `429`.
   - **Por cuenta:** desde el fallo número `APP_LOGIN_LOCKOUT_THRESHOLD`, la cuenta se bloquea 30 s, después 60 s, 120 s, etc. Durante el bloqueo, `429`.
2. **Verificación Argon2id.** Si el email no existe, igual se verifica contra un hash *dummy*: el tiempo de respuesta no revela qué cuentas existen.
3. **Mensaje genérico** `"Credenciales inválidas."` tanto si no existe la cuenta como si la contraseña es incorrecta o el usuario está inactivo.
4. Si sale bien: se crea la sesión, se registra `auth.login` en auditoría y se setea la cookie. Si falla: `auth.login_failed`.

El throttle vive en memoria del proceso. Ver la limitación en [api.md](api.md) §7.

## 4. Alta de usuarios: solo por invitación

No hay registro público. El flujo es:

```mermaid
sequenceDiagram
  participant Ad as Admin
  participant A as api
  participant U as Usuario nuevo
  Ad->>A: Usuarios → Invitar (email, nombre, roles)
  A->>A: crea users (sin contraseña) + token invite (48 h, un solo uso)
  A-->>Ad: link /set-password?token=...
  Ad->>U: entrega el link por un canal interno (no hay SMTP)
  U->>A: GET /set-password?token=... → formulario
  U->>A: POST contraseña (mín. 10 caracteres)
  A->>A: consume el token, crea la identidad local, revoca sesiones previas
  A-->>U: 303 → /login
```

- Ningún admin conoce nunca la contraseña de otro usuario.
- **Nuevo link** (en la tabla de usuarios) invalida los links anteriores sin usar y genera uno nuevo. Sirve también como reseteo de contraseña asistido.

### Primer administrador

Las migraciones no crean usuarios, para no dejar credenciales hardcodeadas. El primer admin se crea por CLI. El comando es idempotente: si el usuario existe, le asegura el rol `admin`.

```bash
make platform-create-admin ADMIN_EMAIL=persona@unlp.edu.ar ADMIN_NAME="Nombre Apellido"   # pide la contraseña
make platform-create-admin-dev                                                            # admin local de .env.example
```

## 5. Permisos (RBAC)

**Regla de oro:** el código verifica **permisos atómicos, nunca nombres de rol**. Los roles son agrupadores que se pueden editar.

### Catálogo actual (`packages/platform/rbac/permissions.py`)

| Permiso | Habilita |
|---|---|
| `admin:users.manage` | Invitar, desactivar o activar usuarios y asignarles roles |
| `admin:roles.manage` | Editar permisos de roles (reservado: la pantalla todavía no existe). También resuelve los HITL de un `kind` sin permiso mapeado |
| `admin:audit.read` | Ver la bitácora de auditoría |
| `runs:diagnostic.run` | Lanzar runs de diagnóstico |
| `runs:view_all` | Ver runs de todos los usuarios (sin él, solo los propios) |
| `workflow:bulk_import.run` | Lanzar, cancelar y retomar importaciones |
| `hitl:validate_regex` | Revisar el regex del separador del crosswalk |
| `hitl:error_review` | Resolver las revisiones de errores del pipeline (reintentar, corregir o cancelar). Reemplaza a `hitl:dedup_review` y `hitl:dspace_target` (migración `0006`, spec 015) |
| `hitl:approve_import` | Aprobar la importación definitiva |

Taxonomía para los permisos que vienen: `tool:*`, tools del agente, por ejemplo `tool:dspace.create_item` (fase 4). Los permisos `hitl:*` y su relación con cada HITL están en [hitl.md](hitl.md).

### Roles de sistema (creados por las migraciones `0003` y `0005`, ajustados por la `0006`)

| Rol | Permisos |
|---|---|
| `admin` | todos |
| `catalogador` | `runs:diagnostic.run`, `workflow:bulk_import.run` y los tres `hitl:*` |
| `revisor` | `runs:view_all` y los tres `hitl:*` |

Un catalogador puede resolver los HITL de sus propias importaciones, incluida la aprobación final. Si la institución quiere separación de funciones (quien lanza no aprueba), basta con quitarle `hitl:approve_import` al rol.

### Dónde se aplica

1. **Endpoints y vistas:** `Depends(require_permission(CODE))` → `403`.
2. **Visibilidad de recursos:** por ejemplo `flows.can_view_run`. Un recurso ajeno responde `404`.
3. **Templates:** `current_user.has_permission(P.X)` muestra u oculta enlaces y botones. Es solo usabilidad: la seguridad la aplican los puntos 1 y 2.
4. **Worker:** recarga el usuario y sus permisos al iniciar cada job, a partir del `user_id` (ver [worker.md](worker.md) §3).

### Protección contra auto-bloqueo

Un usuario no puede desactivarse a sí mismo ni quitarse `admin:users.manage`. Así se evita que el único admin deje la plataforma sin administración.

## 6. Auditoría

`audit_events` registra quién hizo qué, cuándo y desde qué IP. Se ve en **Auditoría** (permiso `admin:audit.read`).

| Acción | Cuándo |
|---|---|
| `auth.login` / `auth.login_failed` / `auth.logout` | Sesiones (en un login fallido, el email va en `target`) |
| `auth.password_set` / `auth.password_changed` | Contraseñas |
| `admin.user_invited` / `admin.user_reinvited` | Invitaciones |
| `admin.user_roles_changed` / `admin.user_activated` / `admin.user_deactivated` | Administración |
| `runs.launched` | Lanzamiento de un run |
| `imports.launched` / `imports.cancelled` / `imports.resumed` | Importaciones |
| `hitl.resolved` | Respuesta a un HITL (`data`: run, kind, opción) |
| `cli.create_admin` | Bootstrap por CLI |

Cada evento se confirma en la misma transacción que la acción que registra.
