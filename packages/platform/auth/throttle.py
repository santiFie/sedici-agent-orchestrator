"""
Protección contra fuerza bruta en el login.

Dos límites, en memoria del proceso `api`:
1. Por IP: como máximo N intentos por minuto (ventana deslizante).
2. Por cuenta: después de K fallos consecutivos la cuenta queda bloqueada un
   tiempo que se duplica con cada fallo extra (30 s, 60 s, 120 s, ...).

Limitación conocida: con varias réplicas de la api cada una lleva su propia
cuenta. Para el despliegue previsto (una réplica) alcanza; si se escala, el
estado pasa a una tabla de Postgres.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field


@dataclass
class _AccountState:
    failures: int = 0
    locked_until: float = 0.0


@dataclass
class LoginThrottle:
    max_attempts_per_ip_per_minute: int
    lockout_threshold: int
    lockout_base_seconds: int
    _ip_attempts: dict[str, deque[float]] = field(default_factory=lambda: defaultdict(deque))
    _accounts: dict[str, _AccountState] = field(default_factory=lambda: defaultdict(_AccountState))

    def check(self, ip: str, email: str, now: float | None = None) -> int:
        """
        Registra un intento y devuelve 0 si se permite, o los segundos a esperar.

        Se llama antes de verificar la contraseña, así un atacante bloqueado no
        consume tiempo de Argon2.
        """
        now = time.monotonic() if now is None else now

        attempts = self._ip_attempts[ip]
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= self.max_attempts_per_ip_per_minute:
            return int(60 - (now - attempts[0])) + 1
        attempts.append(now)

        account = self._accounts[email.lower()]
        if account.locked_until > now:
            return int(account.locked_until - now) + 1
        return 0

    def register_failure(self, email: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        account = self._accounts[email.lower()]
        account.failures += 1
        extra = account.failures - self.lockout_threshold
        if extra >= 0:
            account.locked_until = now + self.lockout_base_seconds * (2**extra)

    def register_success(self, email: str) -> None:
        self._accounts.pop(email.lower(), None)
