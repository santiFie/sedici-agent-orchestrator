"""
Autenticación (login local con sesiones opacas en PostgreSQL).

Frontera: fuera de este paquete nadie sabe cómo se autenticó un usuario;
todos trabajan con `CurrentUser` y `require_permission(...)`.
"""
