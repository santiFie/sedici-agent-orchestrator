"""
Nodo ValidateInputCSVs — Validación temprana de integridad física y de esquema para CSVs de entrada.

Responsable de verificar que:
  1. El archivo `source_csv_path` exista, tenga tamaño > 0, sea legible y contenga datos.
     Si es un `pending_to_review.csv` corregido, quita las columnas que el pipeline había agregado para el
     revisor: el LLM del crosswalk podría tomar una sugerencia sin verificar (`sugerencia_doi`) como dato.
  2. Tenga columna de título (o columna de DOI para enriquecimiento). Si no tiene ninguna, falla temprano.
  3. Tenga columna identificadora ('id', 'doi', 'handle', etc.). Si no existe ninguna,
     genera una columna 'id' autoincremental (1, 2, 3...) y guarda el nuevo archivo en `workspace_dir/source_with_id.csv`.
  4. Emite advertencias (warnings) si faltan columnas habituales ('author', 'date', 'issn', 'type').
  5. Si `repository_csv_path` está definido y no vacío, valida existencia, contenido, columna de título SEDICI
     y columna de identificador SEDICI.

Una validación que falla se registra con el `ErrorContract` (D24): el nodo devuelve
`report(...)` con un code `INPUT_CSV_*` (fatal) y no lanza ninguna excepción.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import pandas as pd

from packages.bulk_import.errors.report import build_error, report
from packages.bulk_import.state import State
# Las reglas de columnas se comparten con la api de la plataforma, que valida
# los archivos subidos antes de encolar el run (packages/csv_rules).
from packages.csv_rules import (
    DOI_EXACT_CANDIDATES,
    DOI_PREFIX_CANDIDATES,
    ID_EXACT_CANDIDATES,
    ID_PREFIX_CANDIDATES,
    SEDICI_ID_HINT,
    SEDICI_TITLE_HINT,
    TITLE_EXACT_CANDIDATES,
    TITLE_PREFIX_CANDIDATES,
    find_matching_column,
    has_sedici_id,
    has_sedici_title,
    is_review_column,
)

logger = logging.getLogger(__name__)


def _is_valid_id_series(series: pd.Series) -> bool:
    """
    Verifica determinísticamente si una serie puede actuar como identificador único y no nulo.
    Condiciones:
      - No contiene valores nulos, vacíos o literales nulos ('nan', 'none').
      - Todos los valores son estrictamente únicos (sin repetidos).
    """
    if series.empty:
        return False
    clean_series = series.astype(str).str.strip()
    has_empty = series.isna() | (clean_series == "") | clean_series.str.lower().isin(["nan", "none"])
    if has_empty.any():
        return False
    return clean_series.is_unique


_find_matching_column = find_matching_column


_NODE = "ValidateInputCSVs"


class _InvalidInputCsv(Exception):
    """Validación fallida: lleva el code y el `context` del `ErrorContract`. No sale del módulo."""

    def __init__(self, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.context = context


def _fail(code: str, message: str, **context: Any) -> None:
    """Corta la validación con el code del catálogo que corresponde."""
    raise _InvalidInputCsv(code, message, **context)


def validate_input_csvs_node(state: State) -> dict[str, Any]:
    """
    Valida la integridad física y estructural de los CSVs de entrada.

    Args:
        state: Estado compartido del grafo.

    Returns:
        dict con actualizaciones al estado si corresponde (ej. nueva ruta `source_csv_path`),
        o el `report(...)` del error si una validación falla (D24).
    """
    try:
        return _validate(state)
    except _InvalidInputCsv as invalid:
        logger.error("[ValidateInputCSVs] %s", invalid)
        return report(build_error(invalid.code, _NODE, str(invalid), **invalid.context))


def _validate(state: State) -> dict[str, Any]:
    """Validaciones del nodo; corta con `_fail` en la primera que no se cumple."""
    updates: dict[str, Any] = {}

    # ── 1. Integridad física de source_csv_path ───────────────────────────────
    source_csv_path = state.get("source_csv_path")
    src = {"path": source_csv_path or "", "file": "source"}
    if not source_csv_path:
        _fail("INPUT_CSV_MISSING", "El campo 'source_csv_path' no está definido en el estado o está vacío.", **src)

    if not os.path.isfile(source_csv_path):
        _fail("INPUT_CSV_MISSING", f"El archivo source_csv_path no existe: '{source_csv_path}'", **src)

    if os.path.getsize(source_csv_path) == 0:
        _fail("INPUT_CSV_EMPTY", f"El archivo source_csv_path está vacío (0 bytes): '{source_csv_path}'", **src)

    try:
        df_source = pd.read_csv(source_csv_path, dtype=str)
    except Exception as exc:
        _fail(
            "INPUT_CSV_UNREADABLE", f"Error al leer el archivo source_csv_path ('{source_csv_path}'): {exc}",
            detail=str(exc), **src,
        )

    if df_source.empty or len(df_source) < 1:
        _fail("INPUT_CSV_EMPTY", f"El archivo source_csv_path ('{source_csv_path}') no contiene filas de datos.", **src)

    review_columns = [column for column in df_source.columns if is_review_column(column)]
    if review_columns:
        logger.info("[ValidateInputCSVs] Se descartan las columnas de revisión de '%s': %s", source_csv_path, review_columns)
        df_source = df_source.drop(columns=review_columns)
    columns = list(df_source.columns)

    # ── 2. Reglas de Título y DOI para source_csv_path ────────────────────────
    has_title = _find_matching_column(columns, TITLE_EXACT_CANDIDATES, TITLE_PREFIX_CANDIDATES) is not None
    has_doi = _find_matching_column(columns, DOI_EXACT_CANDIDATES, DOI_PREFIX_CANDIDATES) is not None

    if not has_title and not has_doi:
        _fail(
            "INPUT_CSV_MISSING_COLUMNS",
            f"El archivo source_csv_path ('{source_csv_path}') no contiene columna de título ni de DOI. "
            f"Columnas encontradas: {columns}",
            columns_found=[str(c) for c in columns], required=["title_or_doi"], **src,
        )
    elif not has_title and has_doi:
        logger.info(
            "[ValidateInputCSVs] El archivo '%s' no posee columna de título, pero sí columna de DOI. "
            "Se continúa la ejecución permitiendo enriquecer los títulos mediante DOI.",
            source_csv_path,
        )

    # ── 3. Reglas de Identificador ('id') para source_csv_path ─────────────────
    valid_id_col = None
    for col in columns:
        col_clean = str(col).strip().lower()
        if "doi" in col_clean:
            continue
        is_candidate = (
            col_clean in ID_EXACT_CANDIDATES
            or any(col_clean.startswith(p) for p in ID_PREFIX_CANDIDATES)
        )
        if is_candidate and _is_valid_id_series(df_source[col]):
            valid_id_col = col
            break

    workspace_dir = state.get("workspace_dir") or os.path.dirname(os.path.abspath(source_csv_path))
    if valid_id_col is None:
        os.makedirs(workspace_dir, exist_ok=True)
        new_csv_path = os.path.join(workspace_dir, "source_with_id.csv")

        # Seleccionar nombre seguro para la columna sintética
        syn_col_name = "id" if "id" not in columns else "synthetic_id"

        logger.warning(
            "[ValidateInputCSVs] No se encontró ninguna columna candidata a identificador válida (única y sin nulos) en '%s'. "
            "Se genera automáticamente la columna '%s' autoincremental en '%s'.",
            source_csv_path,
            syn_col_name,
            new_csv_path,
        )

        df_with_id = df_source.copy()
        df_with_id.insert(0, syn_col_name, range(1, len(df_with_id) + 1))
        df_with_id.to_csv(new_csv_path, index=False)

        updates["source_csv_path"] = new_csv_path
        updates["synthetic_id_column"] = syn_col_name
    elif review_columns:
        os.makedirs(workspace_dir, exist_ok=True)
        updates["source_csv_path"] = os.path.join(workspace_dir, "source_without_review.csv")
        df_source.to_csv(updates["source_csv_path"], index=False)

    # ── 4. Advertencia de columnas habituales faltantes ─────────────────────────
    cols_lower = [str(c).strip().lower() for c in columns]
    habitual_checks = {
        "author": any(any(k in c for k in ("author", "autor", "creator", "contributor")) for c in cols_lower),
        "date": any(any(k in c for k in ("date", "fecha", "year", "año")) for c in cols_lower),
        "issn": any("issn" in c for c in cols_lower),
        "type": any(any(k in c for k in ("type", "tipo")) for c in cols_lower),
    }
    missing_habitual = [name for name, present in habitual_checks.items() if not present]
    if missing_habitual:
        logger.warning(
            "[ValidateInputCSVs] Columnas habituales ausentes en source CSV ('%s'): %s",
            source_csv_path,
            missing_habitual,
        )

    # ── 5. Reglas para repository_csv_path (SEDICI) ───────────────────────────
    repo_csv_path = state.get("repository_csv_path")
    if repo_csv_path:
        repo = {"path": repo_csv_path, "file": "repository"}
        if not os.path.isfile(repo_csv_path):
            _fail("INPUT_CSV_MISSING", f"El archivo repository_csv_path no existe: '{repo_csv_path}'", **repo)

        if os.path.getsize(repo_csv_path) == 0:
            _fail("INPUT_CSV_EMPTY", f"El archivo repository_csv_path está vacío (0 bytes): '{repo_csv_path}'", **repo)

        try:
            df_repo = pd.read_csv(repo_csv_path, dtype=str)
        except Exception as exc:
            _fail(
                "INPUT_CSV_UNREADABLE", f"Error al leer el archivo repository_csv_path ('{repo_csv_path}'): {exc}",
                detail=str(exc), **repo,
            )

        if df_repo.empty or len(df_repo) < 1:
            _fail("INPUT_CSV_EMPTY", f"El archivo repository_csv_path ('{repo_csv_path}') no contiene filas de datos.", **repo)

        repo_columns = [str(c) for c in df_repo.columns]

        if not has_sedici_title(repo_columns):
            _fail(
                "INPUT_CSV_MISSING_COLUMNS",
                f"El archivo repository_csv_path ('{repo_csv_path}') no contiene ninguna columna de título SEDICI "
                f"({SEDICI_TITLE_HINT}). Columnas encontradas: {repo_columns}",
                columns_found=repo_columns, required=["sedici_title"], **repo,
            )

        if not has_sedici_id(repo_columns):
            _fail(
                "INPUT_CSV_MISSING_COLUMNS",
                f"El archivo repository_csv_path ('{repo_csv_path}') no contiene ninguna columna de identificador SEDICI "
                f"({SEDICI_ID_HINT}). "
                f"Columnas encontradas: {repo_columns}",
                columns_found=repo_columns, required=["sedici_id"], **repo,
            )

    return updates
