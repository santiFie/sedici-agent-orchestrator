"""Consultas y cambios del RBAC (roles de usuarios, permisos efectivos)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.db.models import Permission, Role, User, role_permissions, user_roles


async def effective_permissions(session: AsyncSession, user_id: uuid.UUID) -> frozenset[str]:
    """Unión de los permisos de todos los roles del usuario (un JOIN de 3 tablas)."""
    stmt = (
        select(Permission.code)
        .join(role_permissions, role_permissions.c.permission_id == Permission.id)
        .join(user_roles, user_roles.c.role_id == role_permissions.c.role_id)
        .where(user_roles.c.user_id == user_id)
        .distinct()
    )
    return frozenset((await session.scalars(stmt)).all())


async def list_roles(session: AsyncSession) -> list[Role]:
    return list((await session.scalars(select(Role).order_by(Role.name))).all())


async def get_roles_by_ids(session: AsyncSession, role_ids: list[uuid.UUID]) -> list[Role]:
    if not role_ids:
        return []
    return list((await session.scalars(select(Role).where(Role.id.in_(role_ids)))).all())


async def get_roles_by_names(session: AsyncSession, names: list[str]) -> list[Role]:
    if not names:
        return []
    return list((await session.scalars(select(Role).where(Role.name.in_(names)))).all())


async def set_user_roles(session: AsyncSession, user: User, roles: list[Role]) -> None:
    """Reemplaza los roles del usuario."""
    user.roles = list(roles)
    await session.flush()
