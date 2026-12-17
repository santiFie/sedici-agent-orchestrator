# Feature Specification: Interfaz web base

**Feature Branch**: `feature/platform-base`
**Created**: 2026-12-17
**Status**: Implementado (as-built)
**Input**: Spec retroactiva de la fase 1. Estructura común de la interfaz web: layout, navegación
según permisos, página de inicio, páginas de error y patrón de formularios y fragmentos HTMX.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Navegar según lo que puedo hacer (Priority: P1)

Una persona que entra ve una barra de navegación con solo las secciones a las que tiene acceso y
una página de inicio con accesos directos.

**Why this priority**: es el marco de todas las pantallas.

**Independent Test**: un catalogador no ve "Usuarios" ni "Auditoría"; un admin ve todo.

**Acceptance Scenarios**:

1. **Given** un usuario con sesión, **When** abre cualquier página, **Then** la barra muestra solo las
   secciones permitidas por sus permisos.
2. **Given** una ruta inexistente o sin permiso, **When** se abre, **Then** se muestra una página 404
   o 403 con el layout de la app.

---

### User Story 2 - Usar formularios sin JavaScript (Priority: P2)

Los formularios funcionan como POST normales; con HTMX activo, las respuestas se integran sin
recargar toda la página.

**Why this priority**: robustez y accesibilidad; no bloquea el uso.

**Independent Test**: enviar un formulario con JavaScript deshabilitado completa la acción y
redirige.

**Acceptance Scenarios**:

1. **Given** un formulario válido, **When** se envía, **Then** se responde con redirección 303
   (o `HX-Redirect` si vino de HTMX), y recargar no reenvía el formulario.
2. **Given** un error de negocio, **When** se envía, **Then** la misma página se muestra con el mensaje
   y el código HTTP del error.

### Edge Cases

- `next` externo en el login: se ignora.
- Modo oscuro del sistema: los estilos lo respetan.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Las páginas MUST renderizarse en el servidor con Jinja; HTMX y su extensión SSE MUST
  servirse vendorizados con versión fija, sin CDN ni build de Node.
- **FR-002**: La navegación MUST depender de los permisos del usuario.
- **FR-003**: Las vistas MUST devolver la página completa o, ante `HX-Request`, un fragmento.
- **FR-004**: Los formularios MUST seguir Post/Redirect/Get.
- **FR-005**: El sistema MUST tener páginas de error 403, 404 y genérica; sin sesión, redirigir a
  `/login?next=` con `next` validado como ruta local.
- **FR-006**: Vistas web y API JSON MUST llamar a los mismos flujos de negocio.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: Ninguna dependencia de Node en el repositorio.
- **SC-002**: Todas las páginas se renderizan en los tests unitarios con dependencias sobrescritas.

## Assumptions

- Las islas React se suman solo para vistas que lo justifiquen con un ADR (ADR 0002).
