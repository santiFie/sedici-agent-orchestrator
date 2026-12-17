# Feature Specification: Login local y sesiones

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 1. Inicio y cierre de sesión con usuario y contraseña
propios de la plataforma, sesiones revocables y protecciones contra fuerza bruta y CSRF.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Iniciar y cerrar sesión (Priority: P1)

Una persona con cuenta activa entra con su email y contraseña, navega la plataforma y, al terminar,
cierra la sesión.

**Why this priority**: toda la plataforma exige identidad; sin login no hay nada usable.

**Independent Test**: con un usuario creado por CLI, entrar por `/login`, ver la página de inicio,
salir y verificar que la cookie vieja recibe 401.

**Acceptance Scenarios**:

1. **Given** un usuario activo, **When** envía credenciales correctas, **Then** recibe una cookie de
   sesión y es redirigido a la página que había pedido (o al inicio).
2. **Given** una sesión activa, **When** el usuario hace logout, **Then** esa sesión queda revocada y
   la cookie deja de servir.
3. **Given** una persona sin sesión, **When** pide una página protegida, **Then** es redirigida a
   `/login?next=<ruta>`; la API JSON responde 401.

---

### User Story 2 - Resistir ataques de fuerza bruta (Priority: P1)

Un atacante prueba contraseñas contra una cuenta o desde una IP; la plataforma lo frena sin revelar
qué cuentas existen.

**Why this priority**: la plataforma escribe en un repositorio institucional; una cuenta comprometida
es grave.

**Independent Test**: superar los intentos por minuto desde una IP devuelve 429; fallar varias veces
contra una cuenta la bloquea por tiempos crecientes.

**Acceptance Scenarios**:

1. **Given** un email inexistente, **When** se intenta entrar, **Then** el mensaje y el tiempo de
   respuesta son los mismos que con una contraseña incorrecta ("Credenciales inválidas.").
2. **Given** una cuenta con N fallos seguidos, **When** se vuelve a intentar, **Then** se responde 429
   durante 30 s, después 60 s, 120 s, etc.

---

### User Story 3 - Cambiar la propia contraseña (Priority: P2)

Un usuario con sesión cambia su contraseña; las demás sesiones abiertas se cierran.

**Why this priority**: higiene de seguridad básica, pero no bloquea el uso diario.

**Independent Test**: desde `/account/password`, cambiar la contraseña y verificar que otra sesión
del mismo usuario recibe 401.

**Acceptance Scenarios**:

1. **Given** la contraseña actual correcta y una nueva de al menos 10 caracteres, **When** se envía el
   formulario, **Then** la contraseña cambia y se revocan todas las sesiones del usuario.

---

### User Story 4 - Bloquear peticiones de otros sitios (Priority: P1)

Un sitio externo intenta disparar una acción (POST) usando la cookie del usuario.

**Why this priority**: sin esto, cualquier página podría lanzar importaciones en nombre de un usuario.

**Independent Test**: un POST con `Origin` distinto de `APP_ALLOWED_ORIGIN` recibe 403.

**Acceptance Scenarios**:

1. **Given** una sesión válida, **When** llega un POST/PUT/PATCH/DELETE sin `Origin` (ni `Referer`)
   del origen permitido, **Then** se rechaza con 403 sin ejecutar la acción.

### Edge Cases

- Usuario desactivado con sesión abierta: la siguiente request recibe 401.
- Sesión vencida (`APP_SESSION_TTL_HOURS`, 8 h): se trata como inexistente.
- `next` apuntando a otro dominio: se ignora (solo rutas locales).
- Varias réplicas de la api: el throttle vive en memoria de cada proceso (limitación conocida).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: El sistema MUST autenticar con email y contraseña verificada con Argon2id.
- **FR-002**: La sesión MUST ser un token opaco aleatorio, del que la base guarda solo el SHA-256, y
  viajar en la cookie `session_id` (`HttpOnly`, `SameSite=Lax`, `Secure` configurable).
- **FR-003**: Cada request MUST validar que la sesión exista, no esté revocada ni vencida y que el
  usuario esté activo.
- **FR-004**: El logout MUST revocar la sesión; cambiar o definir la contraseña y desactivar al
  usuario MUST revocar todas sus sesiones.
- **FR-005**: El login MUST limitar intentos por IP por minuto y bloquear la cuenta de forma
  progresiva tras `APP_LOGIN_LOCKOUT_THRESHOLD` fallos, respondiendo 429.
- **FR-006**: El login MUST responder un mensaje genérico y verificar un hash ficticio cuando el
  email no existe.
- **FR-007**: Toda request mutante MUST validar que `Origin` (o `Referer`) coincida con
  `APP_ALLOWED_ORIGIN`.
- **FR-008**: El sistema MUST exponer `POST /api/auth/login`, `POST /api/auth/logout`,
  `GET /api/auth/me` y las páginas `/login`, `/logout`, `/account/password`.
- **FR-009**: Login correcto, fallido y logout MUST registrarse en la auditoría (spec 005).

### Key Entities

- **User**: identidad lógica (email, nombre, activo).
- **AuthIdentity**: método de autenticación de un usuario (`provider='local'` + hash). Permite sumar
  OIDC o LDAP como otra fila.
- **UserSession**: hash del token, vencimiento, revocación, IP.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Una copia filtrada de la tabla de sesiones no permite entrar (solo hay hashes).
- **SC-002**: Revocar una sesión o desactivar un usuario tiene efecto en la request siguiente.
- **SC-003**: Los tests de integración de login, sesión revocada y 401/403 pasan contra la api real.

## Assumptions

- No hay IdP institucional; si aparece, se suma como otro `provider` (ver roadmap).
- La app se sirve desde un único origen (misma URL para páginas, API y SSE).
- Detrás de HTTPS se activa `APP_SESSION_COOKIE_SECURE=true`.
