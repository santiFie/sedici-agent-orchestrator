"""
Casos de uso de autenticación: login, sesiones, invitaciones y contraseñas.

Las funciones reciben una `AsyncSession` y no hacen commit: lo decide quien
las llama (el endpoint o la CLI), así varias operaciones quedan en una
misma transacción junto con su evento de auditoría.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.platform.auth.models import CurrentUser
from packages.platform.auth.passwords import hash_password, hash_token, new_token, verify_password
from packages.platform.config import get_settings
from packages.platform.db.models import AuthActionToken, AuthIdentity, Role, User, UserSession
from packages.platform.rbac.service import effective_permissions

LOCAL_PROVIDER = "local"
PURPOSE_INVITE = "invite"
PURPOSE_PASSWORD_RESET = "password_reset"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(email: str) -> str:
    return email.strip().lower()


# ─── Identidad ────────────────────────────────────────────────────────────────


async def load_current_user(session: AsyncSession, user_id: uuid.UUID) -> CurrentUser | None:
    """Arma el `CurrentUser` con permisos frescos; None si no existe o está inactivo."""
    user = await session.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return CurrentUser(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        roles=frozenset(role.name for role in user.roles),
        permissions=await effective_permissions(session, user.id),
    )


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == normalize_email(email)))


async def _local_identity(session: AsyncSession, user_id: uuid.UUID) -> AuthIdentity | None:
    return await session.scalar(
        select(AuthIdentity).where(AuthIdentity.user_id == user_id, AuthIdentity.provider == LOCAL_PROVIDER)
    )


# ─── Login y sesiones ─────────────────────────────────────────────────────────


async def authenticate(session: AsyncSession, email: str, password: str) -> User | None:
    """
    Devuelve el usuario si las credenciales son válidas.

    Siempre ejecuta una verificación Argon2 (real o *dummy*) para que el
    tiempo de respuesta no permita enumerar cuentas.
    """
    identity = await session.scalar(
        select(AuthIdentity).where(
            AuthIdentity.provider == LOCAL_PROVIDER,
            AuthIdentity.provider_subject == normalize_email(email),
        )
    )
    password_hash = identity.password_hash if identity else None
    if not verify_password(password, password_hash) or identity is None:
        return None
    user = await session.get(User, identity.user_id)
    if user is None or not user.is_active:
        return None
    return user


async def create_session(
    session: AsyncSession,
    user: User,
    *,
    ip_address: str | None,
    user_agent: str | None,
) -> str:
    """Crea una sesión y devuelve el token crudo (va solo a la cookie)."""
    token = new_token()
    session.add(
        UserSession(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=_now() + timedelta(hours=get_settings().session_ttl_hours),
            ip_address=ip_address,
            user_agent=(user_agent or "")[:512] or None,
        )
    )
    user.last_login_at = _now()
    await session.flush()
    return token


async def resolve_session(session: AsyncSession, token: str) -> CurrentUser | None:
    """Usuario dueño de una sesión vigente, o None (vencida, revocada o usuario inactivo)."""
    user_session = await session.scalar(
        select(UserSession).where(
            UserSession.token_hash == hash_token(token),
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > _now(),
        )
    )
    if user_session is None:
        return None
    return await load_current_user(session, user_session.user_id)


async def revoke_session(session: AsyncSession, token: str) -> None:
    await session.execute(
        update(UserSession)
        .where(UserSession.token_hash == hash_token(token), UserSession.revoked_at.is_(None))
        .values(revoked_at=_now())
    )


async def revoke_all_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=_now())
    )


# ─── Alta por invitación y contraseñas ────────────────────────────────────────


async def create_user(session: AsyncSession, *, email: str, full_name: str, roles: list[Role]) -> User:
    """Crea un usuario sin contraseña (todavía no puede iniciar sesión)."""
    user = User(email=normalize_email(email), full_name=full_name.strip(), roles=list(roles))
    session.add(user)
    await session.flush()
    return user


async def issue_action_token(session: AsyncSession, user: User, purpose: str, ttl: timedelta) -> str:
    """Genera un token de un solo uso e invalida los anteriores del mismo propósito."""
    await session.execute(
        update(AuthActionToken)
        .where(
            AuthActionToken.user_id == user.id,
            AuthActionToken.purpose == purpose,
            AuthActionToken.used_at.is_(None),
        )
        .values(used_at=_now())
    )
    token = new_token()
    session.add(
        AuthActionToken(user_id=user.id, purpose=purpose, token_hash=hash_token(token), expires_at=_now() + ttl)
    )
    await session.flush()
    return token


async def issue_invite(session: AsyncSession, user: User) -> str:
    return await issue_action_token(
        session, user, PURPOSE_INVITE, timedelta(hours=get_settings().invite_ttl_hours)
    )


async def peek_action_token(session: AsyncSession, token: str, purposes: tuple[str, ...]) -> AuthActionToken | None:
    """Token vigente y sin usar (no lo consume)."""
    return await session.scalar(
        select(AuthActionToken).where(
            AuthActionToken.token_hash == hash_token(token),
            AuthActionToken.purpose.in_(purposes),
            AuthActionToken.used_at.is_(None),
            AuthActionToken.expires_at > _now(),
        )
    )


async def consume_action_token(session: AsyncSession, token: str, purposes: tuple[str, ...]) -> User | None:
    """Marca el token como usado y devuelve su usuario (activo), o None si no es válido."""
    action_token = await peek_action_token(session, token, purposes)
    if action_token is None:
        return None
    action_token.used_at = _now()
    user = await session.get(User, action_token.user_id)
    if user is None or not user.is_active:
        return None
    return user


async def set_password(session: AsyncSession, user: User, password: str) -> None:
    """Crea o actualiza la identidad local y revoca las sesiones abiertas."""
    identity = await _local_identity(session, user.id)
    if identity is None:
        identity = AuthIdentity(user_id=user.id, provider=LOCAL_PROVIDER, provider_subject=user.email)
        session.add(identity)
    identity.password_hash = hash_password(password)
    await revoke_all_sessions(session, user.id)
    await session.flush()


async def check_password(session: AsyncSession, user_id: uuid.UUID, password: str) -> bool:
    identity = await _local_identity(session, user_id)
    return verify_password(password, identity.password_hash if identity else None)


async def deactivate_user(session: AsyncSession, user: User) -> None:
    user.is_active = False
    await revoke_all_sessions(session, user.id)
    await session.flush()


async def activate_user(session: AsyncSession, user: User) -> None:
    user.is_active = True
    await session.flush()


async def list_users(session: AsyncSession) -> list[User]:
    return list((await session.scalars(select(User).order_by(User.created_at))).all())


async def has_local_password(session: AsyncSession, user_id: uuid.UUID) -> bool:
    identity = await _local_identity(session, user_id)
    return identity is not None and identity.password_hash is not None
