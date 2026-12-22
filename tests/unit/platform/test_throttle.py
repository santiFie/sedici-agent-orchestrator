"""Límite de intentos de login por IP y bloqueo progresivo por cuenta."""

import pytest

from packages.platform.auth.throttle import LoginThrottle

pytestmark = pytest.mark.unit


def make_throttle() -> LoginThrottle:
    return LoginThrottle(max_attempts_per_ip_per_minute=3, lockout_threshold=2, lockout_base_seconds=10)


def test_ip_limit_blocks_after_max_attempts_and_recovers_after_a_minute():
    throttle = make_throttle()
    for i in range(3):
        assert throttle.check("1.1.1.1", f"u{i}@x.test", now=0) == 0
    assert throttle.check("1.1.1.1", "otro@x.test", now=1) > 0
    # Otra IP no se ve afectada.
    assert throttle.check("2.2.2.2", "otro@x.test", now=1) == 0
    # Pasado un minuto, la ventana se libera.
    assert throttle.check("1.1.1.1", "otro@x.test", now=61) == 0


def test_account_lockout_grows_exponentially():
    throttle = make_throttle()
    email = "persona@x.test"
    throttle.register_failure(email, now=0)
    assert throttle.check("ip-a", email, now=0) == 0          # 1 fallo: sin bloqueo
    throttle.register_failure(email, now=0)                    # 2 fallos: bloqueo de 10 s
    assert 9 <= throttle.check("ip-b", email, now=0) <= 11
    assert throttle.check("ip-c", email, now=11) == 0
    throttle.register_failure(email, now=11)                   # 3 fallos: bloqueo de 20 s
    assert 19 <= throttle.check("ip-d", email, now=11) <= 21


def test_success_resets_the_account_and_email_is_case_insensitive():
    throttle = make_throttle()
    throttle.register_failure("Persona@X.test", now=0)
    throttle.register_failure("persona@x.test", now=0)
    assert throttle.check("ip-a", "PERSONA@x.test", now=0) > 0
    throttle.register_success("persona@x.test")
    assert throttle.check("ip-b", "persona@x.test", now=0) == 0
