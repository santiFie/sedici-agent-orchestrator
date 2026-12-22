"""
Comandos de administración.

    python -m apps.api.cli create-admin --email admin@unlp.edu.ar --name "Nombre"

`create-admin` es idempotente: si el usuario existe, le asegura el rol
`admin` y (si se pide) le redefine la contraseña. La contraseña se pide por
prompt (o por la variable APP_ADMIN_PASSWORD, útil en scripts), nunca
como argumento para que no quede en el historial del shell.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from packages.platform.audit import service as audit
from packages.platform.auth import service as auth
from packages.platform.auth.passwords import validate_new_password
from packages.platform.db.session import dispose_engine, session_scope
from packages.platform.rbac import service as rbac


def _read_password() -> str:
    password = os.environ.get("APP_ADMIN_PASSWORD")
    if password:
        return password
    password = getpass.getpass("Contraseña: ")
    if password != getpass.getpass("Repetir contraseña: "):
        sys.exit("Las contraseñas no coinciden.")
    return password


async def create_admin(email: str, full_name: str, reset_password: bool) -> None:
    async with session_scope() as session:
        admin_roles = await rbac.get_roles_by_names(session, ["admin"])
        if not admin_roles:
            sys.exit("No existe el rol 'admin'. ¿Corriste las migraciones (make platform-migrate)?")

        user = await auth.get_user_by_email(session, email)
        created = user is None
        if user is None:
            user = await auth.create_user(session, email=email, full_name=full_name, roles=admin_roles)
        elif not any(role.name == "admin" for role in user.roles):
            await rbac.set_user_roles(session, user, [*user.roles, *admin_roles])

        if created or reset_password or not await auth.has_local_password(session, user.id):
            password = _read_password()
            if error := validate_new_password(password):
                sys.exit(error)
            await auth.set_password(session, user, password)
        if not user.is_active:
            await auth.activate_user(session, user)

        await audit.record(session, "cli.create_admin", actor_id=user.id, target=user.email, data={"created": created})
    print(f"Administrador {'creado' if created else 'actualizado'}: {email}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m apps.api.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-admin", help="Crea (o asegura) un usuario administrador")
    create.add_argument("--email", required=True)
    create.add_argument("--name", default="Administrador")
    create.add_argument("--reset-password", action="store_true", help="Redefine la contraseña si el usuario ya existe")
    args = parser.parse_args()

    async def run() -> None:
        try:
            if args.command == "create-admin":
                await create_admin(args.email, args.name, args.reset_password)
        finally:
            await dispose_engine()

    asyncio.run(run())


if __name__ == "__main__":
    main()
