"""
Modelos ORM de la plataforma.

Importar este paquete registra todas las tablas en `Base.metadata`, que es lo
que Alembic usa como referencia del schema.
"""

from packages.platform.db.models.approvals import ApprovalRequest
from packages.platform.db.models.audit import AuditEvent
from packages.platform.db.models.auth import AuthActionToken, AuthIdentity, User, UserSession
from packages.platform.db.models.rbac import Permission, Role, role_permissions, user_roles
from packages.platform.db.models.runs import Run, RunEvent

__all__ = [
    "ApprovalRequest",
    "AuditEvent",
    "AuthActionToken",
    "AuthIdentity",
    "Permission",
    "Role",
    "Run",
    "RunEvent",
    "User",
    "UserSession",
    "role_permissions",
    "user_roles",
]
