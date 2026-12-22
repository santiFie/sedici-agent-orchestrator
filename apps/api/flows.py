"""
Casos de uso de la aplicación compartidos por la API JSON y las páginas web.

Cada flujo valida, ejecuta el servicio de dominio de `packages.platform`,
registra la auditoría y hace `commit()`. Los routers (`apps/api/routes/*`) y
las vistas (`apps/web/views/*`) solo traducen request ↔ flujo ↔ respuesta,
así ambas interfaces se comportan igual.

Los errores esperables se informan con `FlowError` (mensaje para el usuario
y código HTTP sugerido).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import get_login_throttle
from packages.platform.audit import service as audit
from packages.platform.auth import service as auth
from packages.platform.auth.models import CurrentUser
from packages.platform.auth.passwords import validate_new_password
from packages.platform.db.models import Run, User
from packages.platform.queue import DIAGNOSTIC_TASK, RUNS_QUEUE, queue_app
from packages.platform.rbac import service as rbac
from packages.platform.rbac.permissions import ADMIN_USERS_MANAGE, RUNS_VIEW_ALL
from packages.platform.runs import service as runs

MAX_DIAGNOSTIC_STEPS = 60


class FlowError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ─── Login ────────────────────────────────────────────────────────────────────

GENERIC_LOGIN_ERROR = "Credenciales inválidas."


@dataclass(frozen=True)
class LoginResult:
    user: User
    session_token: str


async def login(db: AsyncSession, *, email: str, password: str, ip: str | None, user_agent: str | None) -> LoginResult:
    throttle = get_login_throttle()
    wait = throttle.check(ip or "unknown", email)
    if wait:
        raise FlowError(f"Demasiados intentos. Probá de nuevo en {wait} segundos.", 429)

    user = await auth.authenticate(db, email, password)
    if user is None:
        throttle.register_failure(email)
        await audit.record(db, "auth.login_failed", target=auth.normalize_email(email), ip_address=ip)
        await db.commit()
        # Mismo mensaje exista o no la cuenta: no permite enumerar usuarios.
        raise FlowError(GENERIC_LOGIN_ERROR, 401)

    throttle.register_success(email)
    token = await auth.create_session(db, user, ip_address=ip, user_agent=user_agent)
    await audit.record(db, "auth.login", actor_id=user.id, ip_address=ip)
    await db.commit()
    return LoginResult(user=user, session_token=token)


async def logout(db: AsyncSession, *, token: str | None, user: CurrentUser | None, ip: str | None) -> None:
    if token:
        await auth.revoke_session(db, token)
    if user is not None:
        await audit.record(db, "auth.logout", actor_id=user.id, ip_address=ip)
    await db.commit()


# ─── Contraseñas ──────────────────────────────────────────────────────────────


async def complete_invite(db: AsyncSession, *, token: str, password: str, ip: str | None) -> User:
    """Define la contraseña desde un link de invitación (o de reseteo)."""
    if error := validate_new_password(password):
        raise FlowError(error)
    user = await auth.consume_action_token(db, token, (auth.PURPOSE_INVITE, auth.PURPOSE_PASSWORD_RESET))
    if user is None:
        raise FlowError("El link no es válido o ya venció. Pedile uno nuevo a un administrador.", 400)
    await auth.set_password(db, user, password)
    await audit.record(db, "auth.password_set", actor_id=user.id, ip_address=ip)
    await db.commit()
    return user


async def change_password(
    db: AsyncSession,
    *,
    user: CurrentUser,
    current_password: str,
    new_password: str,
    ip: str | None,
    user_agent: str | None,
) -> str:
    """Cambia la contraseña, revoca todas las sesiones y devuelve una sesión nueva."""
    if not await auth.check_password(db, user.id, current_password):
        raise FlowError("La contraseña actual no es correcta.", 400)
    if error := validate_new_password(new_password):
        raise FlowError(error)
    db_user = await db.get(User, user.id)
    assert db_user is not None
    await auth.set_password(db, db_user, new_password)
    token = await auth.create_session(db, db_user, ip_address=ip, user_agent=user_agent)
    await audit.record(db, "auth.password_changed", actor_id=user.id, ip_address=ip)
    await db.commit()
    return token


# ─── Runs ─────────────────────────────────────────────────────────────────────


def can_view_run(user: CurrentUser, run: Run) -> bool:
    return run.created_by == user.id or user.has_permission(RUNS_VIEW_ALL)


async def get_visible_run(db: AsyncSession, user: CurrentUser, run_id: uuid.UUID) -> Run:
    """El run si el usuario puede verlo. Si no, 404 (no se revela que existe)."""
    run = await runs.get_run(db, run_id)
    if run is None or not can_view_run(user, run):
        raise FlowError("Run no encontrado.", 404)
    return run


async def list_visible_runs(db: AsyncSession, user: CurrentUser, limit: int = 50) -> list[Run]:
    created_by = None if user.has_permission(RUNS_VIEW_ALL) else user.id
    return await runs.list_runs(db, created_by=created_by, limit=limit)


async def launch_diagnostic(db: AsyncSession, *, user: CurrentUser, steps: int, fail: bool) -> Run:
    """
    Crea el run y encola el job.

    El run se confirma antes de encolar: así el worker siempre lo encuentra.
    Si encolar falla, el run queda marcado como fallido.
    """
    if not 1 <= steps <= MAX_DIAGNOSTIC_STEPS:
        raise FlowError(f"La cantidad de pasos tiene que estar entre 1 y {MAX_DIAGNOSTIC_STEPS}.")
    run = await runs.create_run(db, kind="diagnostic", created_by=user.id, input={"steps": steps, "fail": fail})
    await audit.record(db, "runs.launched", actor_id=user.id, target=str(run.id), data={"kind": "diagnostic"})
    await db.commit()

    try:
        # `lock`: Procrastinate no ejecuta en paralelo dos jobs con el mismo lock.
        await queue_app.configure_task(DIAGNOSTIC_TASK, queue=RUNS_QUEUE, lock=f"run:{run.id}").defer_async(
            run_id=str(run.id), user_id=str(user.id), steps=steps, fail=fail
        )
    except Exception as exc:
        await runs.fail_run(db, run, f"No se pudo encolar el job: {exc}")
        await db.commit()
        raise FlowError("No se pudo encolar el run.", 503) from exc
    return run


# ─── Administración de usuarios ───────────────────────────────────────────────


@dataclass(frozen=True)
class InviteResult:
    user: User
    invite_token: str


async def create_user_with_invite(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    email: str,
    full_name: str,
    role_ids: list[uuid.UUID],
) -> InviteResult:
    email = auth.normalize_email(email)
    if "@" not in email or not full_name.strip():
        raise FlowError("Completá un email válido y el nombre.")
    if await auth.get_user_by_email(db, email) is not None:
        raise FlowError("Ya existe un usuario con ese email.", 409)
    roles = await rbac.get_roles_by_ids(db, role_ids)
    try:
        user = await auth.create_user(db, email=email, full_name=full_name, roles=roles)
    except IntegrityError as exc:
        await db.rollback()
        raise FlowError("Ya existe un usuario con ese email.", 409) from exc
    token = await auth.issue_invite(db, user)
    await audit.record(
        db, "admin.user_invited", actor_id=actor.id, target=email, data={"roles": [r.name for r in roles]}
    )
    await db.commit()
    return InviteResult(user=user, invite_token=token)


async def _get_user(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise FlowError("Usuario no encontrado.", 404)
    return user


async def reinvite(db: AsyncSession, *, actor: CurrentUser, user_id: uuid.UUID) -> InviteResult:
    """Genera un link nuevo de definición de contraseña (invalida el anterior)."""
    user = await _get_user(db, user_id)
    token = await auth.issue_invite(db, user)
    await audit.record(db, "admin.user_reinvited", actor_id=actor.id, target=user.email)
    await db.commit()
    return InviteResult(user=user, invite_token=token)


async def set_user_roles(
    db: AsyncSession, *, actor: CurrentUser, user_id: uuid.UUID, role_ids: list[uuid.UUID]
) -> User:
    user = await _get_user(db, user_id)
    roles = await rbac.get_roles_by_ids(db, role_ids)
    if user.id == actor.id:
        # Evita que un admin se quite por error la administración de usuarios
        # (y, si es el único, deje la app sin nadie que pueda devolvérsela).
        new_permissions = {permission.code for role in roles for permission in role.permissions}
        if ADMIN_USERS_MANAGE not in new_permissions:
            raise FlowError("No podés quitarte a vos mismo el permiso de administrar usuarios.")
    await rbac.set_user_roles(db, user, roles)
    await audit.record(
        db, "admin.user_roles_changed", actor_id=actor.id, target=user.email, data={"roles": [r.name for r in roles]}
    )
    await db.commit()
    return user


async def set_user_active(db: AsyncSession, *, actor: CurrentUser, user_id: uuid.UUID, active: bool) -> User:
    user = await _get_user(db, user_id)
    if user.id == actor.id and not active:
        raise FlowError("No podés desactivar tu propio usuario.")
    if active:
        await auth.activate_user(db, user)
    else:
        await auth.deactivate_user(db, user)
    await audit.record(
        db, "admin.user_activated" if active else "admin.user_deactivated", actor_id=actor.id, target=user.email
    )
    await db.commit()
    return user
