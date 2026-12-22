"""Hashing de contraseñas (Argon2id), política de contraseñas y tokens opacos."""

import pytest

from packages.platform.auth.passwords import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    hash_token,
    new_token,
    validate_new_password,
    verify_password,
)

pytestmark = pytest.mark.unit


def test_hash_password_uses_argon2id_and_verifies():
    password_hash = hash_password("una-clave-larga")
    assert password_hash.startswith("$argon2id$")
    assert verify_password("una-clave-larga", password_hash)
    assert not verify_password("otra-clave-larga", password_hash)


def test_same_password_produces_different_hashes():
    assert hash_password("una-clave-larga") != hash_password("una-clave-larga")


def test_verify_without_hash_returns_false():
    # Caso "el email no existe": se verifica contra un hash dummy y siempre falla.
    assert verify_password("cualquier-cosa", None) is False


@pytest.mark.parametrize(
    "password, ok",
    [
        ("a" * MIN_PASSWORD_LENGTH, True),
        ("a" * (MIN_PASSWORD_LENGTH - 1), False),
        (" " + "a" * MIN_PASSWORD_LENGTH, False),
        ("a" * MIN_PASSWORD_LENGTH + " ", False),
    ],
)
def test_validate_new_password(password, ok):
    assert (validate_new_password(password) is None) is ok


def test_tokens_are_unique_and_hash_is_stable_sha256():
    token = new_token()
    assert token != new_token()
    assert len(token) >= 40
    digest = hash_token(token)
    assert digest == hash_token(token)
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    assert digest != token
