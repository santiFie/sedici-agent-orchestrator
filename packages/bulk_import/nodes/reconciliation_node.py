"""
Nodo MetadataReconciliation — Paso 4 del pipeline.

Filtra los ítems del repositorio origen que no son duplicados y
realiza un JOIN con el CSV original para recuperar sus metadatos completos.

Encapsula la lógica de reconciliación en la clase `MetadataReconciler`,
que puede testearse de forma independiente al grafo LangGraph.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import pandas as pd
from langsmith import traceable

from packages.bulk_import.errors.artifacts import ArtifactReadError
from packages.bulk_import.nodes.crosswalk_base.helpers import (
    build_value_joiner,
    multi_value_source_columns,
    read_crosswalk_config,
)
from packages.bulk_import.nodes.enrichment_rules import CATALOG_ONLY_COLUMNS
from packages.bulk_import.nodes.termination_node import build_termination, phase_of

logger = logging.getLogger(__name__)

_NODE = "MetadataReconciliation"

# Columnas que pueden ser propagadas desde el CSV genérico enriquecido
_ENRICHABLE_COLUMNS = ["author", "date", "doi", "issn", "isbn", "citation", "subject", "type", *CATALOG_ONLY_COLUMNS]
# Las que además no se pueden repetir con el nombre genérico si la fuente ya las tiene (`_fill_existing`)
_SINGLE_COLUMNS = ["title", "description"]

# Valores que pandas interpreta como vacíos pero debemos tratar como tales
_EMPTY_VALUES = {"", "nan", "None"}


# ---------------------------------------------------------------------------
# Servicio de reconciliación (lógica pura, sin dependencia del State)
# ---------------------------------------------------------------------------

class MetadataReconciler:
    """
    Servicio de reconciliación de metadatos post-deduplicación.

    Recibe los DataFrames del resultado del deduplicador y del CSV fuente
    original, y devuelve un DataFrame con los ítems que deben importarse
    (los que no son duplicados según el umbral de similitud).

    Soporta dos formatos de output del deduplicador:
      - Formato backend REST: columnas `id_document1`, `id_document2`, `similarity`.
      - Formato legacy/mock:  columnas `id`, `total` (score escalado 0-100).

    Attributes:
        umbral_seguro:    Porcentaje de similitud por debajo del cual se
                          considera que el ítem NO es un duplicado.
        generic_to_source: Mapeo de nombre de campo genérico al nombre de
                           columna original en el CSV fuente.
        id_column:        Columna de clave de fila que agregó el `PreDedupSanitizer`
                          (`dedup_row_id_column`). Si está en el DataFrame, es el
                          identificador: coincide con el `id` que recibió el Deduplicador.
    """

    def __init__(
        self,
        umbral_seguro: int = 10,
        generic_to_source: Optional[dict[str, str]] = None,
        id_column: Optional[str] = None,
    ) -> None:
        self._umbral = umbral_seguro
        self._generic_to_source = generic_to_source or {}
        self._id_column = id_column

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def reconcile(self, df_dedup: pd.DataFrame, df_source: pd.DataFrame) -> pd.DataFrame:
        """
        Filtra df_source para retener solo los ítems que NO son duplicados
        según el resultado del deduplicador.

        Args:
            df_dedup:  DataFrame con el output del deduplicador.
            df_source: DataFrame con los metadatos originales del CSV fuente.

        Returns:
            DataFrame filtrado con los ítems a importar.
        """
        id_col_source = self._resolve_id_column(df_source)

        if self._is_rest_format(df_dedup):
            return self._reconcile_rest_format(df_dedup, df_source, id_col_source)
        return self._reconcile_legacy_format(df_dedup, df_source, id_col_source)

    def propagate_enrichment(
        self,
        df_reconciled: pd.DataFrame,
        df_generic: pd.DataFrame,
    ) -> pd.DataFrame:
        """
        Propaga los campos enriquecidos del CSV genérico al DataFrame reconciliado.

        Rellena los campos vacíos en df_reconciled con los valores del CSV
        genérico enriquecido (ej. author, date, doi) usando el ID como clave.
        También propaga a las columnas originales de la fuente si el nombre
        difiere del genérico.

        Args:
            df_reconciled: DataFrame filtrado de ítems a importar.
            df_generic:    DataFrame del CSV genérico con columnas enriquecidas.

        Returns:
            df_reconciled con los campos vacíos completados donde sea posible.

        Raises:
            ValueError: si falta la columna de id en alguno de los dos CSV o si el CSV genérico
                tiene `id` repetidos. Son invariantes rotas (el sanitizer asigna claves únicas):
                no se sigue sin el enriquecimiento en silencio.
        """
        id_col_source = self._resolve_id_column(df_reconciled)
        if not id_col_source:
            raise ValueError(
                "[MetadataReconciliation] No se encontró la columna de id en el CSV reconciliado: "
                "no se puede propagar el enriquecimiento."
            )
        if "id" not in df_generic.columns:
            raise ValueError(
                "[MetadataReconciliation] El CSV genérico enriquecido no tiene la columna 'id': "
                "no se puede propagar el enriquecimiento."
            )
        duplicated = df_generic["id"][df_generic["id"].duplicated()].unique().tolist()
        if duplicated:
            raise ValueError(
                "[MetadataReconciliation] El CSV genérico enriquecido tiene ids repetidos "
                f"({len(duplicated)}; por ejemplo: {duplicated[:5]}): no se puede propagar el enriquecimiento."
            )

        df_out = df_reconciled.copy()
        df_generic_indexed = df_generic.set_index("id")

        for col in _ENRICHABLE_COLUMNS:
            if col not in df_generic_indexed.columns:
                continue

            mapped_values = df_out[id_col_source].map(df_generic_indexed[col])
            df_out = self._fill_column(df_out, col, mapped_values)
            df_out = self._fill_source_column(df_out, col, mapped_values)

        for col in _SINGLE_COLUMNS:
            if col in df_generic_indexed.columns:
                df_out = self._fill_existing(df_out, col, df_out[id_col_source].map(df_generic_indexed[col]))
        return df_out

    # ------------------------------------------------------------------
    # Métodos de reconciliación por formato
    # ------------------------------------------------------------------

    def _is_rest_format(self, df_dedup: pd.DataFrame) -> bool:
        """Determina si el DataFrame viene del formato backend REST."""
        return "similarity" in df_dedup.columns and "id_document1" in df_dedup.columns

    def _reconcile_rest_format(
        self,
        df_dedup: pd.DataFrame,
        df_source: pd.DataFrame,
        id_col_source: Optional[str],
    ) -> pd.DataFrame:
        """Reconcilia usando el formato backend REST (columna `similarity`)."""
        duplicate_ids = self._extract_rest_duplicate_ids(df_dedup)

        if id_col_source and duplicate_ids:
            return df_source[
                ~df_source[id_col_source].astype(str).isin(duplicate_ids)
            ].copy()

        return df_source.copy()

    def _reconcile_legacy_format(
        self,
        df_dedup: pd.DataFrame,
        df_source: pd.DataFrame,
        id_col_source: Optional[str],
    ) -> pd.DataFrame:
        """Reconcilia usando el formato legacy/mock (columna `total`)."""
        score_col = "total" if "total" in df_dedup.columns else df_dedup.columns[-1]
        id_col_dedup = "id" if "id" in df_dedup.columns else df_dedup.columns[0]

        df_to_import = df_dedup[
            pd.to_numeric(df_dedup[score_col], errors="coerce").fillna(0) < self._umbral
        ]

        if id_col_source is None:
            return df_source.iloc[df_to_import.index].copy()

        return df_source[
            df_source[id_col_source].isin(df_to_import[id_col_dedup])
        ].copy()

    def _extract_rest_duplicate_ids(self, df_dedup: pd.DataFrame) -> set[str]:
        """Extrae los IDs de la fuente (id_document2) considerados duplicados."""
        scores = df_dedup["similarity"].apply(self._parse_similarity_score)
        duplicate_mask = scores >= self._umbral
        return set(
            df_dedup.loc[duplicate_mask, "id_document2"].dropna().astype(str).unique()
        )

    def _parse_similarity_score(self, val: Any) -> float:
        """
        Normaliza un valor de similitud al rango [0, 100].

        Los valores "NO_DUPLICATE" y nulos se convierten a 0.0.
        Los scores en [0, 1] se escalan a porcentaje si el umbral es > 1.
        Los valores no numéricos desconocidos se asumen como 100.0 (duplicado).
        """
        _NON_DUPLICATE_MARKERS = {"NO_DUPLICATE", "NONE", ""}

        if pd.isna(val) or str(val).strip().upper() in _NON_DUPLICATE_MARKERS:
            return 0.0
        try:
            score = float(val)
            if score <= 1.0 and self._umbral > 1:
                score *= 100.0
            return score
        except (ValueError, TypeError):
            return 100.0

    # ------------------------------------------------------------------
    # Resolución de la columna ID
    # ------------------------------------------------------------------

    def _resolve_id_column(self, df: pd.DataFrame) -> Optional[str]:
        """
        Identifica la columna que actúa como identificador en el DataFrame.

        Estrategia:
          0. Columna de clave de fila del sanitizer (`id_column`), si está.
          1. Columna mapeada al campo genérico 'id' según el crosswalk config.
          2. Fallback heurístico: candidatos comunes por nombre.

        Returns:
            Nombre de la columna ID o None si no se encuentra.
        """
        # 0. Clave de fila del PreDedupSanitizer
        if self._id_column and self._id_column in df.columns:
            return self._id_column

        # 1. Columna explícita desde el crosswalk config
        id_from_mapping = self._generic_to_source.get("id")
        if id_from_mapping:
            candidates = [c.strip() for c in id_from_mapping.split("+") if c.strip()]
            for candidate in candidates:
                if candidate in df.columns:
                    return candidate

        # 2. Fallback heurístico
        _FALLBACK_ID_CANDIDATES = [
            "id", "sedici.identifier.other", "dc.identifier.uri",
            "doi", "pmid", "handle", "url", "uri",
        ]
        columns_lower = {col.lower(): col for col in df.columns}
        for candidate in _FALLBACK_ID_CANDIDATES:
            if candidate.lower() in columns_lower:
                return columns_lower[candidate.lower()]

        return None

    # ------------------------------------------------------------------
    # Propagación de enriquecimiento
    # ------------------------------------------------------------------

    def _fill_column(
        self,
        df: pd.DataFrame,
        col: str,
        mapped_values: pd.Series,
    ) -> pd.DataFrame:
        """Rellena los valores vacíos en `col` con los de `mapped_values`."""
        if col not in df.columns:
            df[col] = mapped_values
            return df

        df = df.copy()
        if df[col].dtype != "object":
            df[col] = df[col].astype("object")

        mask_empty = df[col].isna() | df[col].astype(str).str.strip().isin(_EMPTY_VALUES)
        df.loc[mask_empty, col] = mapped_values[mask_empty]
        return df

    def _fill_existing(self, df: pd.DataFrame, col: str, mapped_values: pd.Series) -> pd.DataFrame:
        """
        Completa el dato en todas las columnas que la fuente ya tenga para él, y solo crea la genérica si
        no hay ninguna.

        Dos columnas del mismo dato van al mismo metadato de SEDICI y el motor de crosswalk no las combina:
        gana la última, aunque esté vacía. Además, el valor del CSV genérico puede no ser el de la fuente:
        el separador de autores también se aplicó al título y al resumen.
        """
        source_col = self._generic_to_source.get(col)
        if col in df.columns or source_col not in df.columns:
            df = self._fill_column(df, col, mapped_values)
        return self._fill_source_column(df, col, mapped_values)

    def _fill_source_column(
        self,
        df: pd.DataFrame,
        generic_col: str,
        mapped_values: pd.Series,
    ) -> pd.DataFrame:
        """
        Propaga bidireccional: si la columna original tiene otro nombre
        (ej. 'Journal/Book' para 'citation'), también la actualiza.
        """
        source_col = self._generic_to_source.get(generic_col)
        if not source_col or source_col == generic_col or source_col not in df.columns:
            return df

        df = df.copy()
        if df[source_col].dtype != "object":
            df[source_col] = df[source_col].astype("object")

        mask_empty = (
            df[source_col].isna() | df[source_col].astype(str).str.strip().isin(_EMPTY_VALUES)
        )
        df.loc[mask_empty, source_col] = mapped_values[mask_empty]
        return df


# ---------------------------------------------------------------------------
# Helpers de I/O de crosswalk config
# ---------------------------------------------------------------------------

def load_crosswalk_mappings(config_path: Any) -> tuple[dict[str, str], dict[str, str]]:
    """
    Lee un archivo de configuración de crosswalk y devuelve los mapeos entre
    las cabeceras originales del CSV fuente y los campos destino genéricos.

    Returns:
        tuple (source_to_generic, generic_to_source):
          - source_to_generic: Dict con clave cabecera fuente → campo genérico.
          - generic_to_source: Dict con clave campo genérico → cabecera fuente.
    """
    source_to_generic: dict[str, str] = {}
    generic_to_source: dict[str, str] = {}

    # Sin config (crosswalk de la fuente salteado) no hay mapeos. Un config indicado que no se puede
    # leer es una invariante rota: `read_crosswalk_config` lanza `ArtifactReadError` (fatal)
    mappings, _ = read_crosswalk_config(config_path)
    for m in mappings:
        if isinstance(m, dict):
            left = m.get("left", "").strip()
            replace = m.get("replace", "").strip()
            if left and replace:
                source_to_generic[left] = replace
                generic_to_source[replace] = left

    return source_to_generic, generic_to_source


def separate_multi_values(df: pd.DataFrame, config_path: Any) -> pd.DataFrame:
    """
    Separa los autores y los temas con el `separator_regex` del config de la fuente, si tiene uno.

    El CSV reconciliado conserva los valores originales, así que hay que separarlos de nuevo antes de
    SEDICI. No se hace en el config hacia SEDICI porque el motor aplica el regex a todas las columnas:
    uno pensado para autores pegados ("AadE.") también parte títulos ("75 GeV" → "75 Ge|V"). Un
    separador literal sí se copia al config (`separator_settings_from_source`).
    """
    mappings, options = read_crosswalk_config(config_path)
    join_values = build_value_joiner(options) if options.get("separator_regex") else None
    if join_values is None:
        return df
    df = df.copy()
    for column in multi_value_source_columns(mappings, list(df.columns)):
        df[column] = df[column].map(lambda value: join_values(value) if isinstance(value, str) else value)
    return df


# ---------------------------------------------------------------------------
# Alias de compatibilidad (importado por tests y graph.py)
# ---------------------------------------------------------------------------

def _load_crosswalk_mappings(config_path: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Alias de compatibilidad para `load_crosswalk_mappings`."""
    return load_crosswalk_mappings(config_path)


def _resolve_source_id_column(
    state: dict,
    df_source: Any,
    generic_to_source: Any = None,
) -> Any:
    """
    Alias de compatibilidad para tests que importan esta función directamente.

    Delega en `MetadataReconciler._resolve_id_column` usando el estado del grafo
    para construir el reconciler con la config de crosswalk adecuada.
    """
    if state.get("input_source_type") == "pdf_minio":
        if "id" in df_source.columns:
            return "id"

    if generic_to_source is None:
        _, generic_to_source = load_crosswalk_mappings(state.get("source_crosswalk_config"))

    reconciler = MetadataReconciler(generic_to_source=generic_to_source or {})
    return reconciler._resolve_id_column(df_source)


def _metadata_source_path(state: dict) -> str:
    """
    CSV con los metadatos a reconciliar: la fuente saneada del `PreDedupSanitizer`
    (sin cuarentena y con la clave de fila) si existe; si no, el curado o la fuente.
    """
    sanitized = state.get("sanitized_source_csv_path")
    if sanitized and os.path.isfile(sanitized):
        return sanitized
    return state.get("curated_csv_path") or state["source_csv_path"]


def _read_generic_csv(path: Optional[str]) -> pd.DataFrame:
    """
    Lee el CSV genérico enriquecido para propagar sus valores.

    Raises:
        ArtifactReadError: si no hay ruta, el archivo no existe o no se puede leer. Con el
            enriquecimiento habilitado, el genérico tiene que existir: lo escribe el sanitizer.
    """
    if not path:
        raise ArtifactReadError("<generic_source_csv_path vacío>", "csv", "el estado no tiene la ruta del CSV genérico")
    if not os.path.isfile(path):
        raise ArtifactReadError(path, "csv", "el archivo no existe")
    try:
        return pd.read_csv(path, dtype=str)
    except (OSError, UnicodeDecodeError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise ArtifactReadError(path, "csv", str(exc)) from exc


# ---------------------------------------------------------------------------
# Nodo del grafo
# ---------------------------------------------------------------------------

@traceable(name="MetadataReconciliation", run_type="chain")
def metadata_reconciliation(state: dict) -> dict[str, Any]:
    """
    Paso 4 — Reconciliación de metadatos.

    Con el CSV de resultado del deduplicador, filtra los ítems del repositorio
    origen que no son duplicados y realiza un JOIN con el CSV original para
    recuperar sus metadatos completos sin mapear.

    Si no queda ningún ítem, el lote finaliza con `empty_batch`: no es un error, y seguir consumiría el
    LLM y los servicios de la exportación para nada.
    """
    umbral_seguro = state.get("umbral_seguro") or 10

    _, generic_to_source = load_crosswalk_mappings(state.get("source_crosswalk_config"))
    reconciler = MetadataReconciler(
        umbral_seguro=umbral_seguro,
        generic_to_source=generic_to_source,
        id_column=state.get("dedup_row_id_column"),
    )

    df_dedup  = pd.read_csv(state["dedup_output_csv_path"], dtype=str)
    source_path = _metadata_source_path(state)
    # dtype=str: una clave como "00123" no se convierte en 123 y sigue coincidiendo con la del Deduplicador
    df_source = pd.read_csv(source_path, dtype=str)

    df_reconciled = reconciler.reconcile(df_dedup, df_source)
    # Antes de propagar: los valores enriquecidos o corregidos ya vienen separados
    df_reconciled = separate_multi_values(df_reconciled, state.get("source_crosswalk_config"))

    # Propagación de enriquecimiento (si el subgrafo de enriquecimiento estuvo habilitado). No se
    # captura nada: un genérico ilegible es fatal (CSV_UNREADABLE) y una invariante rota, nivel 3
    if state.get("enrichment_enabled", False):
        df_generic = _read_generic_csv(state.get("generic_source_csv_path"))
        df_reconciled = reconciler.propagate_enrichment(df_reconciled, df_generic)

    # Propagación de correcciones aplicadas (sanitizador y recuperación reactiva)
    applied_corrections = state.get("applied_corrections", [])
    if applied_corrections:
        id_col_rec = reconciler._resolve_id_column(df_reconciled)
        if id_col_rec:
            for corr in applied_corrections:
                col = corr.get("column")
                row_id = str(corr.get("row_id", ""))
                cleaned = corr.get("cleaned")
                target_col = col if col in df_reconciled.columns else reconciler._generic_to_source.get(col)
                if col and not target_col and cleaned is not None:
                    # La fuente no tiene este metadato (p. ej. `type` inferido en un export de PubMed):
                    # se crea la columna genérica para no perder la corrección
                    df_reconciled[col] = pd.NA
                    target_col = col
                if target_col and target_col in df_reconciled.columns and cleaned is not None:
                    mask = df_reconciled[id_col_rec].astype(str) == row_id
                    df_reconciled.loc[mask, target_col] = cleaned
                elif cleaned is not None:
                    logger.warning(
                        "[MetadataReconciliation] Corrección de '%s' sin aplicar en la fila %s: la columna de "
                        "origen '%s' no está en la fuente.", col, row_id, target_col,
                    )

    # Eliminación de las columnas identificadoras temporales antes de exportar a SEDICI:
    # la de la ingesta (`synthetic_id_column`) y la clave de fila del sanitizer (`dedup_row_id_column`)
    for temp_col in (state.get("synthetic_id_column"), state.get("dedup_row_id_column")):
        if temp_col and temp_col in df_reconciled.columns:
            df_reconciled = df_reconciled.drop(columns=[temp_col])
            logger.info(
                "[MetadataReconciliation] Columna temporal '%s' eliminada antes de exportar.", temp_col,
            )

    output_dir = os.path.dirname(state["reconciled_csv_path"])
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    df_reconciled.to_csv(state["reconciled_csv_path"], index=False)

    logger.info(
        "[MetadataReconciliation] %d ítems seleccionados → '%s'",
        len(df_reconciled), state["reconciled_csv_path"],
    )
    if len(df_reconciled) == 0:
        # No afirma que ya estén publicados: superar el umbral es una coincidencia posible, y puede
        # haber registros en cuarentena
        message = (
            f"La deduplicación no dejó registros para importar (umbral de similitud: {umbral_seguro} %). "
            "Los que estén en cuarentena siguen pendientes de revisión."
        )
        logger.warning("[MetadataReconciliation] %s", message)
        return {"termination": build_termination("empty_batch", "EMPTY_BATCH", phase_of(_NODE), _NODE, message)}
    return {}
