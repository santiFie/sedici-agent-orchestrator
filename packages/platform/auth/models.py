"""Identidad resuelta del usuario que hace una request o lanzó un job."""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class CurrentUser:
    """
    Usuario autenticado con sus permisos efectivos *en este momento*.

    Se reconstruye en cada request y al iniciar cada job del worker (que solo
    recibe el `user_id`), así un permiso quitado o un usuario desactivado se
    aplica de inmediato. Nunca se guarda en el `State` de un grafo.
    """

    id: uuid.UUID
    email: str
    full_name: str
    roles: frozenset[str]
    permissions: frozenset[str]

    def has_permission(self, code: str) -> bool:
        return code in self.permissions
