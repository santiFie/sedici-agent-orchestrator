"""Estados de una solicitud HITL y mapeo de cada tipo de HITL a su permiso."""

from __future__ import annotations

import logging
from enum import StrEnum

from packages.platform.rbac import permissions as P

logger = logging.getLogger(__name__)


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"
    # El run se canceló antes de que alguien respondiera.
    CANCELLED = "cancelled"
    # Un tramo nuevo del grafo generó otra pregunta mientras esta seguía pendiente:
    # ya no se puede responder.
    SUPERSEDED = "superseded"


# `HitlRequest.kind` → permiso que hace falta para responder (decisión D6).
# El mapeo vive en la plataforma: el pipeline (`packages.bulk_import`) no sabe de usuarios.
KIND_PERMISSIONS: dict[str, str] = {
    "validate_regex": P.HITL_VALIDATE_REGEX,
    # Revisión genérica de un error del pipeline (`ErrorReview[<nodo>]`, spec 015)
    "error_review": P.HITL_ERROR_REVIEW,
    "approve_import": P.HITL_APPROVE_IMPORT,
}

# Un `kind` nuevo sin mapear queda pendiente y solo lo puede resolver quien
# administra roles (hasta que se agregue al mapeo y a una migración de seed).
UNMAPPED_KIND_PERMISSION = P.ADMIN_ROLES_MANAGE


def required_permission(kind: str) -> str:
    permission = KIND_PERMISSIONS.get(kind)
    if permission is None:
        logger.warning("HITL de tipo '%s' sin permiso mapeado: queda reservado a %s", kind, UNMAPPED_KIND_PERMISSION)
        return UNMAPPED_KIND_PERMISSION
    return permission
