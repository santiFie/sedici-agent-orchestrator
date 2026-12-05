"""
Agente de Recuperación Reactiva de Errores de Deduplicación.

Recibe el diagnóstico determinista del error y los casos similares recuperados
desde la Memoria Episódica (Zero-LLM Retrieval) para formular una propuesta
de corrección estructurada.

Decide autónomamente si aplicar la corrección (alta certeza y no ambigüedad)
o derivar al operador, en dos nodos separados a propósito:

  DedupRecoveryNode ──reparado──→ Deduplicate
        └── no reparado → ErrorReview[Deduplicate] (HITL) ──accept / CSV manual──→ Deduplicate
                                  └── abort → END

Al reanudar un `interrupt()`, LangGraph re-ejecuta el nodo entero. Si el LLM y
la autorreparación estuvieran en el mismo nodo que el `interrupt()`, cada
reanudación pediría otra decisión al LLM: el operador podría terminar aplicando
una propuesta que no vio, o su respuesta podría descartarse (H3). Por eso la
decisión queda guardada en el `context` del error (`recovery_decision`, D6) y
ErrorReview[Deduplicate] solo la lee. Este módulo aporta las dos opciones propias
de dedup (`accept_proposal`, `provide_manual_csv`) y el presentador de la evidencia.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Mapping, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.agent.dedup_recovery.handlers import (
    AcceptProposalHandler,
    ProvideManualCsvHandler,
    RecoveryContext,
    persist_success_episode,
)
from core.agent.dedup_recovery.models import RecoveryDecision
from core.agent.dedup_recovery.transaction import CsvTransaction
from core.errors.contract import ErrorCategory, ErrorContract
from core.errors.escalation import count_recovery_attempt
from core.errors.report import clear_error, escalate
from core.errors.review import FunctionOption, OptionHandler, key_value_presenter
from core.memory.episodic_memory.models import EpisodeQueryResult
from core.memory.episodic_memory.retriever import (
    extract_error_context,
    retrieve_relevant_episodes,
)
from core.utils.config import config
from core.utils.get_local_model import FallbackLLM
from core.utils.hitl import (
    CodeBlock,
    EvidenceBlock,
    HitlOption,
    HitlRequest,
    KeyValueBlock,
    TableBlock,
    TextBlock,
)
from core.utils.prompt_loader import load_agent_prompt

logger = logging.getLogger(__name__)

# Compatibilidad hacia atrás
_persist_success_episode = persist_success_episode


def format_episodes_for_prompt(episodes: list[EpisodeQueryResult]) -> str:
    """Formatea la lista de episodios similares para inyección Few-Shot en el prompt."""
    if not episodes:
        return "(No se encontraron episodios similares previos. Resuelve el caso analizando la causa raíz desde cero.)"

    lines: list[str] = []
    for idx, res in enumerate(episodes, 1):
        ep = res.episode
        lines.append(f"--- Caso Previo #{idx} (Similitud: {res.similarity_score * 100:.1f}%) ---")
        lines.append(f"- Problema: {ep.payload.error_summary}")
        lines.append(f"- Muestra causante: '{ep.payload.culprit_sample}'")
        lines.append(f"- Estrategia aplicada: {ep.payload.transformation_strategy}")
        lines.append(f"- Solución técnica: {ep.payload.solution_applied}")
        lines.append(f"- Justificación: {ep.payload.reasoning}")
        lines.append("")
    return "\n".join(lines).strip()


def build_recovery_system_prompt(episodes_text: str) -> str:
    """Carga y formatea el System Prompt del agente de recuperación desde agent_prompts/."""
    return load_agent_prompt("dedup_recovery_agent", episodes_text=episodes_text)


@traceable(name="DedupRecoveryAgent", run_type="chain")
async def invoke_recovery_agent(
    error_msg: str,
    source_name: str,
    csv_path: str,
    episodes: list[EpisodeQueryResult],
    llm: Optional[Any] = None,
) -> RecoveryDecision:
    """
    Invoca al LLM para analizar el error e inferir la decisión de recuperación.
    """
    # Lee el CSV (muestras del error) y el archivo del prompt: va en un hilo
    context = await asyncio.to_thread(extract_error_context, error_msg, csv_path)
    episodes_text = format_episodes_for_prompt(episodes)
    system_prompt = await asyncio.to_thread(build_recovery_system_prompt, episodes_text)

    user_content = (
        f"Se produjo un fallo en el Deduplicador para la fuente '{source_name}':\n"
        f"- Mensaje de error: {error_msg}\n"
        f"- Columna identificada: {context['affected_column']}\n"
        f"- Muestras extraídas del error: {context['sample_tokens']}\n"
        f"- Archivo CSV: {csv_path}\n\n"
        f"Analiza la anomalía y emite tu decisión estructurada de recuperación."
    )

    if llm is None:
        model_factory = FallbackLLM(
            groq_model=config.DEDUP_RECOVERY_MODEL,
            openrouter_model=config.DEDUP_RECOVERY_MODEL_OPENROUTER,
        )
        resolved_llm = model_factory.resolve()
    else:
        resolved_llm = llm

    structured_llm = resolved_llm.with_structured_output(RecoveryDecision)
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_content),
    ]

    decision = await structured_llm.ainvoke(messages)
    return decision


def _error_text(err: ErrorContract) -> str:
    """Texto del servicio para el error que se está recuperando (lo que lee el LLM y la memoria)."""
    return err.context.get("detail") or err.message


@traceable(name="DedupRecoveryNode", run_type="chain")
async def dedup_recovery_node(state: dict) -> dict[str, Any]:
    """
    Nodo de Recuperación Reactiva — Se ejecuta tras un fallo en Deduplicate.

    Flujo:
      1. Recupera episodios similares de la memoria episódica determinista.
      2. Invoca al agente de recuperación para diagnosticar y proponer una solución.
      3. Si cumple criterios de autorreparación (is_auto_repairable), ejecuta la
         estrategia atómicamente bajo CsvTransaction y valida la integridad.
      4. Si no es autorreparable o la validación falla, guarda la decisión y los
         errores de la autorreparación en el context del error para ErrorReview[Deduplicate].

    No llama a `interrupt()`: el LLM corre una sola vez y su decisión queda en el
    checkpoint (H3). Cada ejecución suma un intento en `recovery_attempts["Deduplicate"]`,
    el presupuesto de N1 que lee el router de escalamiento (D10).

    El nodo corre en el event loop: la consulta al LLM es async y el trabajo
    síncrono (memoria episódica en Chroma, estrategia sobre el CSV) se hace con
    `asyncio.to_thread`.
    """
    err: ErrorContract = state["node_errors"]["Deduplicate"]
    error_msg = _error_text(err)
    source_name = state.get("source_name", "unknown")
    csv_path = state.get("generic_source_csv_path", "")
    attempt = count_recovery_attempt(state, "Deduplicate")

    logger.info(
        "[DedupRecoveryNode] Iniciando análisis reactivo de %s (intento %d) para '%s'.",
        err.code,
        attempt["recovery_attempts"]["Deduplicate"],
        source_name,
    )

    # 1. Recuperar memoria episódica
    episodes = await asyncio.to_thread(
        retrieve_relevant_episodes,
        tool="deduplicator",
        source_name=source_name,
        error_msg=error_msg,
        csv_path=csv_path,
        top_k=2,
        error_code=err.code,
    )

    # 2. Decisión del agente
    decision = await invoke_recovery_agent(
        error_msg=error_msg,
        source_name=source_name,
        csv_path=csv_path,
        episodes=episodes,
    )

    logger.info(
        "[DedupRecoveryNode] Decisión: estrategia='%s', confianza='%s', ambigua=%s",
        decision.strategy,
        decision.confidence,
        decision.is_ambiguous,
    )

    return await asyncio.to_thread(
        _apply_decision, state, err, decision, error_msg, source_name, csv_path, attempt,
    )


def _apply_decision(
    state: dict,
    err: ErrorContract,
    decision: RecoveryDecision,
    error_msg: str,
    source_name: str,
    csv_path: str,
    attempt: dict[str, Any],
) -> dict[str, Any]:
    """
    Pasos 3 y 4 de `dedup_recovery_node`: autorreparación o derivación a revisión humana.

    Es síncrono (estrategia sobre el CSV, transacción y memoria episódica): el
    nodo lo corre en un hilo.
    """
    # Opción A: El agente cree que lo puede resolver
    repair_errors: list[str] = []
    if decision.is_auto_repairable:
        with CsvTransaction(csv_path) as tx:
            result = decision.execute(csv_path)
            validation = tx.validate()
            if result.status == "ok" and validation.is_valid:
                tx.commit()
                logger.info("[DedupRecoveryNode] Autorreparación validada exitosamente.")
                persist_success_episode(decision, error_msg, source_name, resolved_by="autonomous", error_code=err.code)

                new_corrections = list(state.get("applied_corrections", []))
                new_corrections.extend(result.corrections)

                return {
                    **clear_error("Deduplicate"),
                    **attempt,
                    "applied_corrections": new_corrections,
                }

            tx.rollback()
            logger.warning(
                "[DedupRecoveryNode] Falló autorreparación (resultado: %s, validación: %s).",
                result.status,
                validation.errors,
            )
            if result.status != "ok":
                repair_errors.append(result.error_message or f"La estrategia terminó con estado '{result.status}'.")
            repair_errors.extend(validation.errors)

    # Opción B: El agente solicita supervisión humana o hubo un fallo en autorreparación.
    # La decisión y los errores de la autorreparación se suman al context del error (D6, regla 3).
    logger.info("[DedupRecoveryNode] Se deriva a revisión humana (ErrorReview[Deduplicate]).")
    escalated = escalate(
        err, ErrorCategory.HUMAN_RECOVERABLE,
        by="DedupRecoveryNode", reason="agent_failed",
        recovery_decision=decision.model_dump(mode="json"), auto_repair_errors=repair_errors,
    )
    return {"node_errors": {"Deduplicate": escalated}, **attempt}


class ManualCsvFields(BaseModel):
    """Campos de la opción `provide_manual_csv`."""

    model_config = ConfigDict(extra="forbid")

    csv_path: str = Field(min_length=1, title="Ruta del CSV corregido")

    @field_validator("csv_path")
    @classmethod
    def _must_exist(cls, value: str) -> str:
        if not os.path.isfile(value):
            raise ValueError(f"El archivo '{value}' no existe.")
        return value


# ---------------------------------------------------------------------------
# Revisión humana: opciones y presentador de ErrorReview[Deduplicate]
# ---------------------------------------------------------------------------

def _decision(err: ErrorContract) -> Optional[RecoveryDecision]:
    """Decisión del agente guardada en el `context` del error, si la hay."""
    raw = err.context.get("recovery_decision")
    return RecoveryDecision.model_validate(raw) if raw else None


def _recovery_context(err: ErrorContract, state: Mapping[str, Any]) -> RecoveryContext:
    return RecoveryContext(
        state=dict(state),
        decision=_decision(err),
        error_msg=_error_text(err),
        source_name=state.get("source_name", "unknown"),
        csv_path=state.get("generic_source_csv_path", ""),
        error_code=err.code,
    )


def _has_proposal(err: ErrorContract, state: Mapping[str, Any]) -> bool:
    """Sin estrategia de corrección (manual_review), no hay propuesta para aplicar."""
    decision = _decision(err)
    return decision is not None and decision.strategy != "manual_review"


def _has_decision(err: ErrorContract, state: Mapping[str, Any]) -> bool:
    return _decision(err) is not None


DEDUP_REVIEW_OPTIONS: list[OptionHandler[ErrorContract]] = [
    FunctionOption(
        HitlOption(id="accept_proposal", label="Aplicar la propuesta del agente", intent="primary"),
        lambda err, values, state: AcceptProposalHandler().handle(values, _recovery_context(err, state)),
        available=_has_proposal,
    ),
    FunctionOption(
        HitlOption(id="provide_manual_csv", label="Usar un CSV corregido manualmente", fields=ManualCsvFields),
        lambda err, values, state: ProvideManualCsvHandler().handle(values, _recovery_context(err, state)),
        available=_has_decision,
    ),
]
"""Opciones propias de dedup para `ErrorReview[Deduplicate]` (`retry_later` y `abort` son genéricas)."""


def dedup_recovery_presenter(err: ErrorContract, state: Mapping[str, Any]) -> list[EvidenceBlock]:
    """Evidencia de un error de dedup: el texto del servicio, el diagnóstico y la propuesta del agente."""
    decision = _decision(err)
    if decision is None:
        return key_value_presenter(err, state)

    evidence: list[EvidenceBlock] = [
        CodeBlock(title="Error del deduplicador", code=err.context.get("detail") or err.message),
        TextBlock(title="Diagnóstico del agente", text=decision.diagnosis),
        KeyValueBlock(
            title="Propuesta del agente",
            items={
                "Estrategia": decision.strategy,
                "Columna afectada": decision.target_column,
                "Confianza": decision.confidence,
                "Ambigua": decision.is_ambiguous,
                "Justificación": decision.reasoning,
            },
        ),
    ]
    if decision.strategy == "value_mapping" and decision.mapping_rules:
        evidence.append(TableBlock(
            title="Reemplazos propuestos",
            columns=["Valor actual", "Valor nuevo"],
            rows=[[old, new] for old, new in decision.mapping_rules.items()],
        ))
    if decision.strategy == "regex_extraction" and decision.regex_pattern:
        evidence.append(CodeBlock(
            title=f"Regex de extracción (grupo {decision.regex_group})",
            code=decision.regex_pattern,
            language="regex",
        ))

    repair_errors = err.context.get("auto_repair_errors") or []
    if repair_errors:
        evidence.append(TextBlock(
            title="La autorreparación falló",
            text="\n".join(f"- {error}" for error in repair_errors),
        ))
    return evidence
