"""
Configuración de la plataforma (api + worker).

Todas las variables usan el prefijo `APP_` para no chocar con las del
pipeline que ya viven en `.env` (por ejemplo `PG_*` o `DSPACE_*`).
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Valores leídos del entorno (y de `.env` si existe)."""

    model_config = SettingsConfigDict(
        env_prefix="APP_",
        env_file=".env",
        extra="ignore",
    )

    # URL de SQLAlchemy. El driver es psycopg 3 tanto para el engine async
    # de la app como para Alembic (sync) y Procrastinate.
    database_url: str = "postgresql+psycopg://platform:platform@localhost:5433/platform"

    # Origen público de la app. El middleware CSRF compara contra este valor
    # el header Origin (o Referer) de toda request mutante.
    allowed_origin: str = "http://localhost:8010"

    # Sesiones
    session_cookie_name: str = "session_id"
    session_ttl_hours: int = 8
    # En desarrollo se sirve por http, así que la cookie no puede ser Secure.
    session_cookie_secure: bool = False

    # Tokens de un solo uso
    invite_ttl_hours: int = 48

    # Protección contra fuerza bruta en el login
    login_max_attempts_per_ip_per_minute: int = 5
    login_lockout_threshold: int = 5        # fallos consecutivos antes de bloquear la cuenta
    login_lockout_base_seconds: int = 30    # se duplica con cada fallo extra

    # Worker
    worker_concurrency: int = 2

    # Archivos de los runs (volumen compartido entre la api y los workers).
    # Relativo: se resuelve contra el directorio de trabajo (la raíz del repo
    # desde el host). En Docker es /data.
    data_dir: str = "data/platform"

    # Tamaño máximo de cada archivo subido (CSV de origen, exportación de
    # SEDICI, CSV corregido de un HITL)
    max_upload_mb: int = 200

    # Heartbeats de los workers y detección de runs huérfanos. Un worker sin
    # heartbeat durante `stalled_worker_seconds` se considera muerto: lo usan
    # tanto Procrastinate (para borrar workers al arrancar otro) como
    # `detect_orphan_runs`, así un solo número gobierna las dos cosas.
    worker_heartbeat_seconds: int = 10
    stalled_worker_seconds: int = 60

    @property
    def psycopg_conninfo(self) -> str:
        """URL sin el sufijo de driver de SQLAlchemy, para psycopg/Procrastinate."""
        return self.database_url.replace("postgresql+psycopg://", "postgresql://", 1)


@lru_cache
def get_settings() -> Settings:
    """Instancia única de la configuración (se cachea en el proceso)."""
    return Settings()
