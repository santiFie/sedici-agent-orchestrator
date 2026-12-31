"""
Modelos del `context` de un `ErrorContract` (D25).

El `context` es una foto de lo que causó el error, no una copia del estado.
Cada code del catálogo declara su modelo, y `build_error` valida el `context`
contra él. Reglas (P3):

  - Sin campos extra: lo que no está declarado no entra (`extra="forbid"`).
  - Límites de tamaño: `detail` se trunca a `MAX_DETAIL_CHARS` y las muestras
    tienen hasta `MAX_SAMPLE_ROWS` filas. Los artefactos se referencian por ruta.
  - Sin secretos: `detail` se sanea (tokens, contraseñas y emails).
"""

from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_DETAIL_CHARS = 2000
MAX_SAMPLE_ROWS = 5

_REDACTED = "***"
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Encabezado Authorization: Bearer <token>
    (re.compile(r"(Bearer\s+)[^\s\"',}]+", re.IGNORECASE), rf"\g<1>{_REDACTED}"),
    # Pares JSON con claves sensibles: "access": "...", "password": "..."
    (
        re.compile(r'("(?:access|refresh|token|password|secret|api_key)"\s*:\s*)"[^"]*"', re.IGNORECASE),
        rf'\g<1>"{_REDACTED}"',
    ),
    # Direcciones de email (p. ej. DSPACE_EMAIL)
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), f"{_REDACTED}@{_REDACTED}"),
)


def sanitize_detail(text: str) -> str:
    """Quita secretos y datos personales de un texto libre y lo trunca."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    if len(text) > MAX_DETAIL_CHARS:
        text = text[:MAX_DETAIL_CHARS] + " […]"
    return text


class ErrorContext(BaseModel):
    """`context` base: solo el texto del error. Lo usan los codes sin modelo propio."""

    model_config = ConfigDict(extra="forbid")

    detail: Optional[str] = None

    @field_validator("detail")
    @classmethod
    def _sanitize(cls, value: Optional[str]) -> Optional[str]:
        return sanitize_detail(value) if value is not None else None


class ServiceJobContext(ErrorContext):
    """Error de un servicio REST con jobs (crosswalk, deduplicador)."""

    http_status: Optional[int] = None
    job_id: Optional[int] = None


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

class MinioContext(ErrorContext):
    bucket: str
    prefix: str = ""


class PdfFailureSample(BaseModel):
    """Un PDF de la cuarentena: el objeto, el code de su falla y el mensaje (H9)."""

    model_config = ConfigDict(extra="forbid")

    object: str
    code: str
    message: str

    @field_validator("message")
    @classmethod
    def _sanitize(cls, value: str) -> str:
        return sanitize_detail(value)


class PdfBatchContext(MinioContext):
    total: int
    failed: int
    quarantine_path: Optional[str] = None
    sample: list[PdfFailureSample] = Field(default_factory=list, max_length=MAX_SAMPLE_ROWS)


class PathContext(ErrorContext):
    path: str


class InputCsvContext(PathContext):
    file: Literal["source", "repository"]
    columns_found: list[str] = Field(default_factory=list)
    required: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# CrosswalkDedup
# ---------------------------------------------------------------------------

class CrosswalkConfigContext(ErrorContext):
    config_path: str
    missing_columns: list[str] = Field(default_factory=list)
    attempts: int = 0


class SanitizerSchemaContext(PathContext):
    """El CSV genérico no tiene las columnas que exige el Deduplicador, o una columna no tiene ningún dato utilizable."""

    file: Literal["source", "sedici"]
    reason: Literal["missing_columns", "column_unusable"]
    missing_columns: list[str] = Field(default_factory=list)
    columns_found: list[str] = Field(default_factory=list)
    config_path: Optional[str] = None
    rows: int = 0


class SanitizerPreflightContext(ErrorContext):
    """Las copias para el Deduplicador todavía tienen filas que el backend rechazaría."""

    dedup_source_csv_path: Optional[str] = None
    dedup_sedici_csv_path: Optional[str] = None
    violations: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


class CrosswalkJobContext(ServiceJobContext):
    input_path: str
    config_path: str


class EnrichmentContext(PathContext):
    """Falla de AIRA. `path` es el CSV genérico que se estaba enriqueciendo."""

    http_status: Optional[int] = None


class DedupContext(ServiceJobContext):
    output_path: Optional[str] = None
    # Datos de un `400` que señala un CSV (`DataRejected` del cliente): archivo, fila de datos y campo
    backend_message: Optional[str] = None
    file: Optional[Literal["csv_file1", "csv_file2"]] = None
    row: Optional[int] = None
    field: Optional[str] = None

    @field_validator("backend_message")
    @classmethod
    def _sanitize_message(cls, value: Optional[str]) -> Optional[str]:
        return sanitize_detail(value) if value is not None else None


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

class SediciTitleContext(PathContext):
    """Filas del CSV de SEDICI sin título: cuántas y cuáles (las primeras, contando desde 1)."""

    config_path: Optional[str] = None
    rows: int
    missing: int
    sample_rows: list[int] = Field(default_factory=list, max_length=MAX_SAMPLE_ROWS)


class SafContext(ErrorContext):
    csv_path: str
    saf_path: str


class DspaceTargetContext(ErrorContext):
    collection: str
    http_status: Optional[int] = None


class DspaceProcessContext(ErrorContext):
    collection: str
    process_id: Optional[str] = None  # DSpace devuelve el processId como texto
    mapfile_path: Optional[str] = None
