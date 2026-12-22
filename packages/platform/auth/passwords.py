"""
Hashing de contraseñas y de tokens.

- Contraseñas: Argon2id con `pwdlib` (no `passlib`, que está sin mantenimiento).
- Tokens (sesión, invitación): `secrets.token_urlsafe(32)`; en la base solo se
  guarda su SHA-256, así una filtración de la tabla no permite usarlos.
"""

from __future__ import annotations

import hashlib
import secrets

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

_password_hash = PasswordHash((Argon2Hasher(),))

# Hash de una contraseña aleatoria: se verifica contra él cuando el email no
# existe, para que el tiempo de respuesta no revele qué cuentas existen.
_DUMMY_HASH = _password_hash.hash(secrets.token_urlsafe(16))

MIN_PASSWORD_LENGTH = 10


def hash_password(password: str) -> str:
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Verifica en tiempo similar exista o no el hash."""
    if password_hash is None:
        _password_hash.verify(password, _DUMMY_HASH)
        return False
    return _password_hash.verify(password, password_hash)


def validate_new_password(password: str) -> str | None:
    """Devuelve un mensaje de error si la contraseña no cumple la política, o None."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres."
    if password.strip() != password:
        return "La contraseña no puede empezar ni terminar con espacios."
    return None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
