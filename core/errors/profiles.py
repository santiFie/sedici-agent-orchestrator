"""
Registro de perfiles de nodo (D11). Reemplaza a `PHASE_OF`.

Para cada nodo del pipeline declara:
  - `phase`: la fase a la que pertenece (la usa `termination`).
  - `kind`: el tipo de nodo, del que sale su `RetryPolicy`.
  - `classifier`: cómo traduce sus excepciones a codes (camino 2 de D9).
  - `agent`: el nodo de recuperación de N1, si tiene, y su presupuesto.
  - `review`: si tiene un `ErrorReview[<nodo>]` (D20).
  - `resume_points` y `continue_to`: a qué nodo lleva cada intención (D21).

Los nodos `ErrorReview[<nodo>]` no se registran a mano: heredan la fase del
nodo que revisan (D20).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Optional

from langgraph.graph import END
from langgraph.types import RetryPolicy

from core.errors.classifiers import Classifier, classify_deduplicate, crosswalk_classifier
from core.errors.intent import Intent, IntentKind
from core.errors.transient import is_transient


class NodeKind(str, Enum):
    """Tipo de nodo según cómo puede fallar y si es seguro repetirlo."""

    LOCAL = "local"                  # transformación local y determinista
    EXTERNAL = "external"            # servicio externo, seguro de repetir
    PIVOT = "pivot"                  # efecto externo no idempotente: nunca se repite solo
    LLM = "llm"                      # llamada a un modelo (el fallback lo maneja FallbackLLM)
    HITL = "hitl"                    # pregunta al operador
    SUBGRAPH = "subgraph"            # subgrafo compilado: sin handler propio (D27)


# Política de reintentos del nivel 0 por tipo de nodo (D8). Solo los servicios
# externos idempotentes se reintentan solos.
_EXTERNAL_RETRY = RetryPolicy(max_attempts=3, initial_interval=1.0, retry_on=is_transient)
RETRY_POLICIES: Mapping[NodeKind, Optional[RetryPolicy]] = MappingProxyType({
    NodeKind.LOCAL: None,
    NodeKind.EXTERNAL: _EXTERNAL_RETRY,
    NodeKind.PIVOT: None,
    NodeKind.LLM: None,
    NodeKind.HITL: None,
    NodeKind.SUBGRAPH: None,
})


@dataclass(frozen=True)
class NodeProfile:
    """Perfil de un nodo del pipeline."""

    phase: str
    kind: NodeKind
    classifier: Optional[Classifier] = None
    agent: Optional[str] = None           # nodo de N1
    agent_budget: int = 1                 # intentos de N1 por error
    review: bool = False                  # tiene ErrorReview[<nodo>]
    resume_points: Mapping[str, str] = field(default_factory=dict)  # punto lógico → nodo
    continue_to: Optional[str] = None     # destino de CONTINUE

    @property
    def retry_policy(self) -> Optional[RetryPolicy]:
        return RETRY_POLICIES[self.kind]

    @property
    def handles_errors(self) -> bool:
        """True si el nodo lleva `error_handler`: solo las hojas que saben clasificar (D27)."""
        return self.kind is not NodeKind.SUBGRAPH and self.classifier is not None


_INGEST, _CROSSWALK_DEDUP, _EXPORT = "Ingest", "CrosswalkDedup", "Export"
_DSPACE_TARGET = MappingProxyType({"dspace_target": "ValidateDspaceTarget"})

_PROFILES: dict[str, NodeProfile] = {
    # IngestSubgraph
    "PDFIngest":                     NodeProfile(_INGEST, NodeKind.EXTERNAL),
    "CurateMetadata":                NodeProfile(_INGEST, NodeKind.LLM),
    "ValidateInputCSVs":             NodeProfile(_INGEST, NodeKind.LOCAL),
    # CrosswalkDedupSubgraph
    "GenerateSourceCrosswalkConfig": NodeProfile(_CROSSWALK_DEDUP, NodeKind.LLM),
    "SeparatorRegexReview":          NodeProfile(_CROSSWALK_DEDUP, NodeKind.HITL),
    "FinalizeSourceCrosswalkConfig": NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    "MapSourceToGeneric":            NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=crosswalk_classifier("source_csv_path", "source_crosswalk_config"),
    ),
    "BypassSourceCrosswalk":         NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    "EnrichmentSubgraph":            NodeProfile(_CROSSWALK_DEDUP, NodeKind.SUBGRAPH),
    "EnrichMetadata":                NodeProfile(_CROSSWALK_DEDUP, NodeKind.EXTERNAL),
    "MapSediciToGeneric":            NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=crosswalk_classifier("repository_csv_path", "sedici_crosswalk_config"),
    ),
    "PreDedupSanitizer":             NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    "Deduplicate":                   NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=classify_deduplicate, agent="DedupRecoveryNode", review=True,
    ),
    "DedupRecoveryNode":             NodeProfile(_CROSSWALK_DEDUP, NodeKind.LLM),
    "DedupHumanReview":              NodeProfile(_CROSSWALK_DEDUP, NodeKind.HITL),  # pasa a ErrorReview[Deduplicate] en F4
    "MetadataReconciliation":        NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    # ExportSubgraph
    "GenerateSediciTargetConfig":    NodeProfile(_EXPORT, NodeKind.LLM),
    "MapToSediciFormat":             NodeProfile(
        _EXPORT, NodeKind.EXTERNAL,
        classifier=crosswalk_classifier("reconciled_csv_path", "sedici_target_crosswalk_config"),
    ),
    "MetadataCorrections":           NodeProfile(_EXPORT, NodeKind.LOCAL),
    "GenerateSafToImport":           NodeProfile(_EXPORT, NodeKind.LOCAL),
    "ValidateDspaceTarget":          NodeProfile(_EXPORT, NodeKind.EXTERNAL, review=True, resume_points=_DSPACE_TARGET),
    "DspaceTargetReview":            NodeProfile(_EXPORT, NodeKind.HITL),  # pasa a ErrorReview[...] en F4
    "DryRunImport":                  NodeProfile(_EXPORT, NodeKind.EXTERNAL, review=True, resume_points=_DSPACE_TARGET),
    "ApproveImport":                 NodeProfile(_EXPORT, NodeKind.HITL),
    "ImportToDspace":                NodeProfile(_EXPORT, NodeKind.PIVOT),
}

NODE_PROFILES: Mapping[str, NodeProfile] = MappingProxyType(_PROFILES)

UNKNOWN_PHASE = "Unknown"

# ---------------------------------------------------------------------------
# ErrorReview[<nodo>] (D20)
# ---------------------------------------------------------------------------

_REVIEW_NAME = re.compile(r"^ErrorReview\[(?P<node>[^\]]+)\]$")


def review_node_name(node: str) -> str:
    """Nombre del nodo de revisión humana de `node`."""
    return f"ErrorReview[{node}]"


def reviewed_node(name: str) -> Optional[str]:
    """Nodo que revisa `ErrorReview[<nodo>]`, o None si `name` no es un nodo de revisión."""
    match = _REVIEW_NAME.match(name)
    return match.group("node") if match else None


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------

def get_profile(node: str) -> NodeProfile:
    """
    Perfil de un nodo.

    Raises:
        KeyError: si el nodo no está registrado.
    """
    try:
        return NODE_PROFILES[node]
    except KeyError:
        raise KeyError(f"El nodo '{node}' no tiene perfil. Agregalo a core/errors/profiles.py.") from None


def phase_of(node: str) -> str:
    """Fase de un nodo (o del nodo que revisa un `ErrorReview`), o "Unknown"."""
    profile = NODE_PROFILES.get(reviewed_node(node) or node)
    return profile.phase if profile else UNKNOWN_PHASE


def phase_map() -> dict[str, str]:
    """Nodo → fase, incluidos los `ErrorReview[<nodo>]` de los nodos con revisión."""
    phases = {node: profile.phase for node, profile in NODE_PROFILES.items()}
    phases.update({review_node_name(node): p.phase for node, p in NODE_PROFILES.items() if p.review})
    return phases


def node_options(node: str) -> dict[str, Any]:
    """
    Argumentos de `StateGraph.add_node` para el manejo de errores de un nodo (D8, D27):
    su `RetryPolicy` y, si es una hoja que sabe clasificar, el `error_handler` genérico.
    """
    from core.errors.handler import error_handler  # import local: handler depende de este módulo

    profile = get_profile(node)
    options: dict[str, Any] = {}
    if profile.retry_policy is not None:
        options["retry_policy"] = profile.retry_policy
    if profile.handles_errors:
        options["error_handler"] = error_handler
    return options


def resolve_intent(node: str, intent: Intent) -> str:
    """
    Traduce la intención de una opción a un nodo concreto con el perfil de `node` (D21).

    Raises:
        ValueError: si el perfil no declara el punto de reanudación o el destino de CONTINUE.
    """
    profile = get_profile(node)
    if intent.kind is IntentKind.RETRY:
        return node
    if intent.kind is IntentKind.TERMINATE:
        return END
    if intent.kind is IntentKind.CONTINUE:
        if profile.continue_to is None:
            raise ValueError(f"El perfil de '{node}' no declara a dónde sigue CONTINUE.")
        return profile.continue_to
    try:
        return profile.resume_points[intent.point]
    except KeyError:
        raise ValueError(f"El perfil de '{node}' no declara el punto de reanudación '{intent.point}'.") from None
