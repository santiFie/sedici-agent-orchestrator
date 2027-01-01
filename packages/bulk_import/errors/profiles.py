"""
Registro de perfiles de nodo (D11). Reemplaza a `PHASE_OF`.

Para cada nodo del pipeline declara:
  - `phase`: la fase a la que pertenece (la usa `termination`).
  - `kind`: el tipo de nodo, del que sale su `RetryPolicy`.
  - `classifier`: cómo traduce sus excepciones a codes (camino 2 de D9).
  - `agent`: el nodo de recuperación de N1, si tiene, y su presupuesto.
  - `review`: si tiene un `ErrorReview[<nodo>]` (D20).
  - `resume_points` y `continue_to`: a qué nodo lleva cada intención (D21).
  - `timeout`: el `TimeoutPolicy` del nodo, si tiene. Solo se puede usar en
    nodos async (LangGraph lo valida al compilar) y su clasificador tiene que
    reconocer `NodeTimeoutError`.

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
from langgraph.types import RetryPolicy, TimeoutPolicy

from packages.bulk_import.errors.classifiers import (
    Classifier,
    classify_artifact,
    classify_deduplicate,
    classify_enrichment,
    classify_llm,
    classify_pdf_ingest,
    classify_saf,
    crosswalk_classifier,
    dspace_classifier,
    first_match,
)
from packages.bulk_import.errors.intent import Intent, IntentKind
from packages.bulk_import.errors.service_codes import DSPACE_DRY_RUN_CODES, DSPACE_TARGET_CODES
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.utils.config import config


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
    timeout: Optional[TimeoutPolicy] = None  # deadline de cada intento del nodo

    @property
    def retry_policy(self) -> Optional[RetryPolicy]:
        return RETRY_POLICIES[self.kind]

    @property
    def handles_errors(self) -> bool:
        """True si el nodo lleva `error_handler`: solo las hojas que saben clasificar (D27)."""
        return self.kind is not NodeKind.SUBGRAPH and self.classifier is not None


_INGEST, _CROSSWALK_DEDUP, _EXPORT = "Ingest", "CrosswalkDedup", "Export"

# Deadlines por intento (F3 del plan async). El de crosswalk es mayor que el `poll_timeout`
# del cliente más un margen para login, subida y descarga: normalmente vence antes el
# polling, que da un error con más información. El `TimeoutPolicy` corta los casos que el
# cliente no cubre (un request colgado en el límite del timeout de lectura, una suma de
# esperas). El crosswalk tarda ~1,8 ms por fila (con 10.000 filas, unos 18 s).
_CROSSWALK_TIMEOUT = TimeoutPolicy(run_timeout=420)  # poll_timeout por defecto: 300 s

# Deduplicate no tiene un tope de tiempo total: compara todos contra todos y con un export grande
# de SEDICI dura de minutos a horas. Lo que se vigila es que **avance**: el cliente late
# (`get_runtime().heartbeat`) cada vez que cambia el `progress` del job, y si pasan 30 minutos
# sin latidos LangGraph cancela el nodo. Es la red de seguridad: el cliente falla antes, con su
# propio `stall_timeout` (120 s como mínimo) y un error con el `job_id`.
_DEDUP_TIMEOUT = TimeoutPolicy(idle_timeout=1800, refresh_on="heartbeat")

# Los nodos que consultan AIRA trabajan por tandas y laten al terminar cada una: el tope es por tanda, no
# por lote. Una tanda de `/enrich` hace hasta dos solicitudes (por DOI y, para los que no están, por ISBN).
# Vence antes el tiempo de espera del cliente, que da un error con más información.
_ENRICHMENT_TIMEOUT = TimeoutPolicy(idle_timeout=2 * config.AIRA_REQUEST_TIMEOUT + 60, refresh_on="heartbeat")

# DSpace (F4, opción A): el cliente es síncrono y corre en un hilo con
# `asyncio.to_thread`. Al vencer el deadline el nodo termina, pero el hilo sigue
# hasta que vuelva su request; cada request tiene su propio timeout
# (`DEFAULT_TIMEOUT` de `packages/clients/dspace.py`, H5), así que el hilo no queda colgado.
_DSPACE_VALIDATE_TIMEOUT = TimeoutPolicy(run_timeout=60)   # login + GET de la colección
_DSPACE_PROCESS_TIMEOUT = TimeoutPolicy(run_timeout=420)   # zip + lanzamiento + polling (300 s) + archivos
_DSPACE_TARGET = MappingProxyType({"dspace_target": "ValidateDspaceTarget"})

# Los nodos que generan el config de la fuente usan el LLM y, para validar el config, el servicio de
# crosswalk. No se reintentan solos: repetirlos volvería a gastar tokens. Un servicio caído va a su
# `ErrorReview` (D18) y un LLM que falla es fatal (D15).
_SOURCE_CONFIG_CLASSIFIER = first_match(
    classify_artifact, classify_llm, crosswalk_classifier("source_csv_path", "source_crosswalk_config"),
)

# Nodos que leen configs o CSV intermedios del workspace: uno ilegible es fatal (CONFIG_UNREADABLE,
# CSV_UNREADABLE). `classify_artifact` va primero en cada clasificador: solo reconoce `ArtifactReadError`.
_LLM_WITH_ARTIFACTS = first_match(classify_artifact, classify_llm)


def _crosswalk_with_artifacts(input_key: str, config_key: str) -> Classifier:
    """Clasificador de un nodo `Map*`: artefactos ilegibles y errores del servicio de crosswalk."""
    return first_match(classify_artifact, crosswalk_classifier(input_key, config_key))

# Un config que sigue inválido se vuelve a generar desde el principio, no desde el borrador que ya falló
_SOURCE_CONFIG = MappingProxyType({"source_config": "GenerateSourceCrosswalkConfig"})

_PROFILES: dict[str, NodeProfile] = {
    # IngestSubgraph
    "PDFIngest":                     NodeProfile(
        _INGEST, NodeKind.EXTERNAL, classifier=classify_pdf_ingest, review=True,
    ),
    "CurateMetadata":                NodeProfile(_INGEST, NodeKind.LLM, classifier=_LLM_WITH_ARTIFACTS),
    "ValidateInputCSVs":             NodeProfile(_INGEST, NodeKind.LOCAL),
    # CrosswalkDedupSubgraph
    "GenerateSourceCrosswalkConfig": NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.LLM, classifier=_SOURCE_CONFIG_CLASSIFIER, review=True, resume_points=_SOURCE_CONFIG,
    ),
    "SeparatorRegexReview":          NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.HITL, continue_to="FinalizeSourceCrosswalkConfig",
    ),
    "FinalizeSourceCrosswalkConfig": NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.LLM, classifier=_SOURCE_CONFIG_CLASSIFIER, review=True, resume_points=_SOURCE_CONFIG,
    ),
    "MapSourceToGeneric":            NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=_crosswalk_with_artifacts("source_csv_path", "source_crosswalk_config"), review=True,
        timeout=_CROSSWALK_TIMEOUT,
    ),
    "BypassSourceCrosswalk":         NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    "EnrichmentSubgraph":            NodeProfile(_CROSSWALK_DEDUP, NodeKind.SUBGRAPH),
    # `continue_to`: seguir sin AIRA sale del subgrafo, y el lote continúa en `MapSediciToGeneric`
    "EnrichMetadata":                NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL, classifier=classify_enrichment, review=True, continue_to=END,
        timeout=_ENRICHMENT_TIMEOUT,
    ),
    "SuggestMatches":                NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL, classifier=classify_enrichment, review=True, continue_to=END,
        timeout=_ENRICHMENT_TIMEOUT,
    ),
    "MapSediciToGeneric":            NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=_crosswalk_with_artifacts("repository_csv_path", "sedici_crosswalk_config"), review=True,
        timeout=_CROSSWALK_TIMEOUT,
    ),
    "PreDedupSanitizer":             NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL),
    "Deduplicate":                   NodeProfile(
        _CROSSWALK_DEDUP, NodeKind.EXTERNAL,
        classifier=classify_deduplicate, review=True,
        timeout=_DEDUP_TIMEOUT,
    ),
    "MetadataReconciliation":        NodeProfile(_CROSSWALK_DEDUP, NodeKind.LOCAL, classifier=classify_artifact),
    # ExportSubgraph
    "GenerateSediciTargetConfig":    NodeProfile(_EXPORT, NodeKind.LLM, classifier=_LLM_WITH_ARTIFACTS),
    "MapToSediciFormat":             NodeProfile(
        _EXPORT, NodeKind.EXTERNAL,
        classifier=_crosswalk_with_artifacts("reconciled_csv_path", "sedici_target_crosswalk_config"), review=True,
        timeout=_CROSSWALK_TIMEOUT,
    ),
    "MetadataCorrections":           NodeProfile(_EXPORT, NodeKind.LOCAL, classifier=classify_artifact),
    "GenerateSafToImport":           NodeProfile(_EXPORT, NodeKind.LOCAL, classifier=classify_saf),
    "ValidateDspaceTarget":          NodeProfile(
        _EXPORT, NodeKind.EXTERNAL, review=True, resume_points=_DSPACE_TARGET,
        classifier=dspace_classifier(
            "DSPACE_UNAVAILABLE", "DSpace no respondió a tiempo al validar el destino", DSPACE_TARGET_CODES,
        ),
        timeout=_DSPACE_VALIDATE_TIMEOUT,
    ),
    "DryRunImport":                  NodeProfile(
        _EXPORT, NodeKind.EXTERNAL, review=True, resume_points=_DSPACE_TARGET,
        classifier=dspace_classifier(
            "DRY_RUN_FAILED", "El dry-run no terminó dentro del tiempo máximo del nodo", DSPACE_DRY_RUN_CODES,
        ),
        timeout=_DSPACE_PROCESS_TIMEOUT,
    ),
    "ApproveImport":                 NodeProfile(_EXPORT, NodeKind.HITL, continue_to="ImportToDspace"),
    # Pivot: el timeout nunca se reintenta. El proceso pudo haberse lanzado igual en DSpace
    "ImportToDspace":                NodeProfile(
        _EXPORT, NodeKind.PIVOT,
        classifier=dspace_classifier(
            "IMPORT_OUTCOME_UNKNOWN",
            "La importación no terminó dentro del tiempo máximo del nodo. "
            "Verificar en DSpace si se crearon ítems antes de reintentar",
        ),
        timeout=_DSPACE_PROCESS_TIMEOUT,
    ),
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
        raise KeyError(f"El nodo '{node}' no tiene perfil. Agregalo a packages/bulk_import/errors/profiles.py.") from None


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
    su `RetryPolicy`, el `error_handler` genérico si es una hoja que sabe
    clasificar, y su `TimeoutPolicy` si tiene.
    """
    from packages.bulk_import.errors.handler import error_handler  # import local: handler depende de este módulo

    profile = get_profile(node)
    options: dict[str, Any] = {}
    if profile.retry_policy is not None:
        options["retry_policy"] = profile.retry_policy
    if profile.handles_errors:
        options["error_handler"] = error_handler
    if profile.timeout is not None:
        options["timeout"] = profile.timeout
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
