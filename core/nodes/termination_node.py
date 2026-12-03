"""
Nodo FinalizePipeline — cierre del pipeline.

Es el único destino de los gates entre fases y el último nodo del flujo normal.
Fija `pipeline_status` según la finalización registrada en el estado y, si una
fase terminó con errores sin resolver en `node_errors` pero sin finalización,
la sintetiza como fatal (`UNRESOLVED_NODE_ERROR`). Ese caso es el hallazgo H1:
un subgrafo que llega a su END con un error pendiente.
"""

from __future__ import annotations

import logging
from typing import Any, get_args

from langsmith import traceable

from core.state import PipelineTermination

logger = logging.getLogger(__name__)

# Tipos de finalización válidos, tomados del contrato del estado
_TERMINATION_KINDS: tuple[str, ...] = get_args(PipelineTermination.__annotations__["kind"])

# Fase a la que pertenece cada nodo que puede dejar una clave en node_errors.
# Se usa para completar `phase` cuando FinalizePipeline sintetiza la finalización.
PHASE_OF: dict[str, str] = {
    # IngestSubgraph
    "PDFIngest":                     "Ingest",
    "PDFIngest_errors":              "Ingest",  # Clave histórica de PDFIngest (se reemplaza al resolver H4)
    "CurateMetadata":                "Ingest",
    "ValidateInputCSVs":             "Ingest",
    # CrosswalkDedupSubgraph
    "GenerateSourceCrosswalkConfig": "CrosswalkDedup",
    "SeparatorRegexReview":          "CrosswalkDedup",
    "FinalizeSourceCrosswalkConfig": "CrosswalkDedup",
    "MapSourceToGeneric":            "CrosswalkDedup",
    "BypassSourceCrosswalk":         "CrosswalkDedup",
    "EnrichmentSubgraph":            "CrosswalkDedup",
    "MapSediciToGeneric":            "CrosswalkDedup",
    "PreDedupSanitizer":             "CrosswalkDedup",
    "Deduplicate":                   "CrosswalkDedup",
    "DedupRecoveryNode":             "CrosswalkDedup",
    "DedupHumanReview":              "CrosswalkDedup",
    "MetadataReconciliation":        "CrosswalkDedup",
    # ExportSubgraph
    "GenerateSediciTargetConfig":    "Export",
    "MapToSediciFormat":             "Export",
    "MetadataCorrections":           "Export",
    "GenerateSafToImport":           "Export",
    "ValidateDspaceTarget":          "Export",
    "DspaceTargetReview":            "Export",
    "DryRunImport":                  "Export",
    "ApproveImport":                 "Export",
    "ImportToDspace":                "Export",
}

_UNKNOWN_PHASE = "Unknown"


def phase_of(node: str) -> str:
    """Fase a la que pertenece un nodo, o "Unknown" si no está registrado."""
    return PHASE_OF.get(node, _UNKNOWN_PHASE)


def build_termination(
    kind: str,
    code: str,
    phase: str,
    node: str,
    message: str,
) -> PipelineTermination:
    """
    Construye una finalización de fase validando su tipo.

    Raises:
        ValueError: si `kind` no es "fatal", "human_abort" ni "empty_batch".
    """
    if kind not in _TERMINATION_KINDS:
        raise ValueError(
            f"Tipo de finalización inválido: '{kind}'. Valores válidos: {', '.join(_TERMINATION_KINDS)}"
        )
    return PipelineTermination(kind=kind, code=code, phase=phase, node=node, message=message)


def has_unresolved_errors(state: dict) -> bool:
    """
    Indica si quedan errores sin resolver en `node_errors`.

    Un nodo que resuelve su error borra la clave (`.pop()`); una clave con un
    valor vacío tampoco cuenta como error pendiente.
    """
    return any(state.get("node_errors", {}).values())


@traceable(name="FinalizePipeline", run_type="chain")
def finalize_pipeline(state: dict) -> dict[str, Any]:
    """
    Cierre del pipeline: fija `pipeline_status` a partir de la finalización.

      - Sin finalización ni errores pendientes → "completed".
      - Errores pendientes sin finalización    → se sintetiza un fatal
                                                 `UNRESOLVED_NODE_ERROR` → "failed".
      - Finalización "empty_batch"             → "completed".
      - Finalización "fatal" o "human_abort"   → "failed".
    """
    updates: dict[str, Any] = {}
    termination = state.get("termination")

    if termination is None and has_unresolved_errors(state):
        pending = {name: msg for name, msg in state["node_errors"].items() if msg}
        node = next(iter(pending))
        termination = build_termination(
            kind="fatal",
            code="UNRESOLVED_NODE_ERROR",
            phase=phase_of(node),
            node=node,
            message="; ".join(f"{name}: {msg}" for name, msg in pending.items()),
        )
        updates["termination"] = termination

    if termination is None:
        updates["pipeline_status"] = "completed"
        logger.info("[FinalizePipeline] Pipeline completado sin finalizaciones.")
        return updates

    status = "completed" if termination["kind"] == "empty_batch" else "failed"
    updates["pipeline_status"] = status
    logger.warning(
        "[FinalizePipeline] Pipeline detenido en la fase '%s' (nodo '%s'): %s [%s] → %s",
        termination["phase"], termination["node"], termination["code"], termination["kind"], status,
    )
    return updates
