"""
Tests unitarios deterministas para el Agente de Recuperación Reactiva y su nodo LangGraph.

Verifica:
  1. Formateo determinista de episodios para Few-Shot en prompts.
  2. Carga y composición del System Prompt y HumanMessage para el LLM.
  3. Plomería e interfaces de invocación con el modelo estructurado.
  4. Lógica de orquestación del nodo LangGraph (dedup_recovery_node):
     - Flujo de autorreparación exitosa (commit transaccional, actualización de estado).
     - Flujo de rollback ante fallo de validación y derivación a ErrorReview[Deduplicate].
     - Derivación directa a ErrorReview[Deduplicate] para decisiones no autorreparables o ambiguas.
     - Ninguno de los dos casos llama a interrupt(): eso queda en ErrorReview[Deduplicate] (H3).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from core.errors.contract import ErrorCategory
from core.errors.report import build_error

from core.agent.dedup_recovery.agent import (
    build_recovery_system_prompt,
    dedup_recovery_node,
    format_episodes_for_prompt,
    invoke_recovery_agent,
)
from core.agent.dedup_recovery.models import RecoveryDecision, StrategyResult
from core.memory.episodic_memory.models import (
    Episode,
    EpisodeMetadata,
    EpisodePayload,
    EpisodeQueryResult,
)


def _dedup_error(detail: str):
    """Error abierto de Deduplicate con el texto del servicio en `detail` (H4)."""
    return build_error("DEDUP_DATA_REJECTED", "Deduplicate", f"El deduplicador rechazó el lote: {detail}", detail=detail)


@pytest.fixture
def sample_relevant_episode() -> EpisodeQueryResult:
    """Episodio histórico análogo relevante para pruebas deterministas de formato."""
    ep = Episode(
        id="ep_date_english_relevant",
        metadata=EpisodeMetadata(
            tool="deduplicator",
            source_name="unlp_doaj",
            error_code="DEDUP_DATA_REJECTED",
            affected_column="date",
            resolved_by="autonomous",
        ),
        embedding_content="Error al comparar fechas: 1999, June — invalid literal for int() with base 10: 'June'",
        payload=EpisodePayload(
            error_summary="Columna date con mes en texto en inglés.",
            culprit_sample="1999, June",
            transformation_strategy="value_mapping",
            solution_applied={"June": "06", "July": "07"},
            reasoning="Se extrae el año y se mapea el mes textual a su representación numérica ISO.",
        ),
    )
    return EpisodeQueryResult(episode=ep, similarity_score=0.92)


# ---------------------------------------------------------------------------
# 1. Formateo de Memoria Episódica
# ---------------------------------------------------------------------------

def test_format_episodes_empty():
    """Valida el mensaje determinista cuando no existen episodios previos."""
    text = format_episodes_for_prompt([])
    assert "No se encontraron episodios similares previos" in text
    assert "desde cero" in text


def test_format_episodes_populated(sample_relevant_episode: EpisodeQueryResult):
    """Valida que los campos del episodio se serialicen correctamente en el texto para el LLM."""
    text = format_episodes_for_prompt([sample_relevant_episode])
    assert "--- Caso Previo #1 (Similitud: 92.0%) ---" in text
    assert "Columna date con mes en texto en inglés." in text
    assert "1999, June" in text
    assert "value_mapping" in text
    assert "{'June': '06', 'July': '07'}" in text
    assert "Se extrae el año" in text


# ---------------------------------------------------------------------------
# 2. Construcción de Prompts
# ---------------------------------------------------------------------------

def test_build_recovery_system_prompt():
    """Valida que la plantilla en disco se cargue y se interpole la sección de episodios."""
    episodes_text = "CASO_TEST_SIMILITUD_99"
    prompt = build_recovery_system_prompt(episodes_text)
    assert episodes_text in prompt
    assert "Deduplicador" in prompt or "deduplicación" in prompt.lower()


# ---------------------------------------------------------------------------
# 3. Plomería e Integración de invoke_recovery_agent
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invoke_recovery_agent_prompt_and_message_structure():
    """
    Verifica que invoke_recovery_agent extraiga el contexto del error determinísticamente
    y configure las llamadas al LLM con los tipos y contenidos exactos esperados.
    """
    mock_llm = MagicMock()
    mock_structured = MagicMock(ainvoke=AsyncMock())
    mock_llm.with_structured_output.return_value = mock_structured

    fake_decision = RecoveryDecision(
        diagnosis="Diagnóstico de prueba",
        confidence="high",
        is_ambiguous=False,
        strategy="date_normalization",
        target_column="date",
        reasoning="Razón de prueba",
    )
    mock_structured.ainvoke.return_value = fake_decision

    error_msg = "Error al comparar fechas: 1999, June — invalid literal for int() with base 10: 'June'"
    source_name = "unlp_doaj"
    csv_path = "/tmp/test.csv"

    decision = await invoke_recovery_agent(
        error_msg=error_msg,
        source_name=source_name,
        csv_path=csv_path,
        episodes=[],
        llm=mock_llm,
    )

    # 1. Verifica contrato de salida estructurada
    mock_llm.with_structured_output.assert_called_once_with(RecoveryDecision)

    # 2. Verifica estructura de mensajes enviados al LLM
    mock_structured.ainvoke.assert_called_once()
    call_args = mock_structured.ainvoke.call_args[0][0]
    assert len(call_args) == 2

    system_msg, human_msg = call_args
    assert "SystemMessage" in type(system_msg).__name__
    assert "HumanMessage" in type(human_msg).__name__

    # 3. Verifica el contenido determinista extraído en el HumanMessage
    human_content = human_msg.content
    assert source_name in human_content
    assert error_msg in human_content
    assert "date" in human_content  # Columna extraída por extract_error_context
    assert csv_path in human_content

    # 4. El objeto retornado debe ser el devuelto por el structured_llm
    assert decision == fake_decision


@pytest.mark.asyncio
@patch("core.agent.dedup_recovery.agent.FallbackLLM")
async def test_invoke_recovery_agent_resolves_fallback_when_llm_is_none(mock_fallback_class):
    """Verifica que si no se pasa LLM, se inicialice FallbackLLM con la configuración estándar."""
    mock_fallback_instance = MagicMock()
    mock_resolved_llm = MagicMock()
    mock_structured = MagicMock(ainvoke=AsyncMock())
    mock_fallback_class.return_value = mock_fallback_instance
    mock_fallback_instance.resolve.return_value = mock_resolved_llm
    mock_resolved_llm.with_structured_output.return_value = mock_structured
    mock_structured.ainvoke.return_value = RecoveryDecision(
        diagnosis="Diag",
        confidence="high",
        is_ambiguous=False,
        strategy="manual_review",
        reasoning="Reason",
    )

    await invoke_recovery_agent(
        error_msg="Error genérico",
        source_name="fuente_prueba",
        csv_path="/tmp/fake.csv",
        episodes=[],
        llm=None,
    )

    mock_fallback_class.assert_called_once()
    mock_fallback_instance.resolve.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Orquestación del Nodo LangGraph (dedup_recovery_node)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@patch("core.agent.dedup_recovery.agent.persist_success_episode")
@patch("core.agent.dedup_recovery.agent.CsvTransaction")
@patch("core.agent.dedup_recovery.agent.invoke_recovery_agent")
@patch("core.agent.dedup_recovery.agent.retrieve_relevant_episodes")
async def test_dedup_recovery_node_auto_repair_success(
    mock_retrieve,
    mock_invoke,
    mock_tx_cls,
    mock_persist,
):
    """
    Verifica el flujo autorreparable exitoso:
      - Ejecuta transacción atómica.
      - Si la validación es exitosa, hace commit y persiste memoria de éxito.
      - Actualiza el estado incrementando reintentos y limpiando errores de deduplicación.
    """
    mock_retrieve.return_value = []
    decision = RecoveryDecision(
        diagnosis="Error de mes corregible",
        confidence="high",
        is_ambiguous=False,
        strategy="value_mapping",
        target_column="date",
        mapping_rules={"June": "06"},
        reasoning="Mapeo simple",
    )
    mock_invoke.return_value = decision

    # Mock de CsvTransaction
    mock_tx_instance = MagicMock()
    mock_tx_cls.return_value.__enter__.return_value = mock_tx_instance
    mock_tx_instance.validate.return_value = MagicMock(is_valid=True)

    state = {
        "node_errors": {"Deduplicate": _dedup_error("Error en fecha")},
        "source_name": "scopus",
        "generic_source_csv_path": "/tmp/test.csv",
        "applied_corrections": [{"col": "prev"}],
    }

    correction_dict = {"column": "date", "from": "June", "to": "06"}
    with patch.object(
        RecoveryDecision,
        "execute",
        return_value=StrategyResult(status="ok", modified_count=1, corrections=[correction_dict]),
    ):
        result = await dedup_recovery_node(state)

    mock_tx_instance.commit.assert_called_once()
    mock_persist.assert_called_once_with(
        decision, "Error en fecha", "scopus", resolved_by="autonomous", error_code="DEDUP_DATA_REJECTED",
    )
    assert result["recovery_attempts"] == {"Deduplicate": 1}
    assert correction_dict in result["applied_corrections"]
    assert result["node_errors"] == {"Deduplicate": None}  # clear_error: el reducer lo borra


@pytest.mark.asyncio
@patch("core.agent.dedup_recovery.agent.CsvTransaction")
@patch("core.agent.dedup_recovery.agent.invoke_recovery_agent")
@patch("core.agent.dedup_recovery.agent.retrieve_relevant_episodes")
async def test_dedup_recovery_node_auto_repair_rollback_on_invalid_validation(
    mock_retrieve,
    mock_invoke,
    mock_tx_cls,
):
    """
    Verifica que si la autorreparación produce un CSV corrupto o inválido:
      - Se ejecuta rollback de la transacción.
      - La decisión y los errores de validación se suman al context del error (D6).
      - El error sigue abierto, escalado a human_recoverable para ErrorReview[Deduplicate].
    """
    mock_retrieve.return_value = []
    decision = RecoveryDecision(
        diagnosis="Error fecha",
        confidence="high",
        is_ambiguous=False,
        strategy="value_mapping",
        target_column="date",
        mapping_rules={"June": "06"},
        reasoning="Mapeo simple",
    )
    mock_invoke.return_value = decision

    mock_tx_instance = MagicMock()
    mock_tx_cls.return_value.__enter__.return_value = mock_tx_instance
    # Validación falla (ej. pérdida de columnas)
    mock_tx_instance.validate.return_value = MagicMock(is_valid=False, errors=["Columnas perdidas"])

    state = {
        "node_errors": {"Deduplicate": _dedup_error("Error en fecha")},
        "source_name": "scopus",
        "generic_source_csv_path": "/tmp/test.csv",
    }

    with patch.object(
        RecoveryDecision,
        "execute",
        return_value=StrategyResult(status="ok", modified_count=1),
    ):
        result = await dedup_recovery_node(state)

    mock_tx_instance.rollback.assert_called_once()
    mock_tx_instance.commit.assert_not_called()
    err = result["node_errors"]["Deduplicate"]
    assert err.category is ErrorCategory.HUMAN_RECOVERABLE
    assert err.escalations[-1].reason == "agent_failed"
    assert err.context["recovery_decision"] == decision.model_dump(mode="json")
    assert err.context["auto_repair_errors"] == ["Columnas perdidas"]
    assert err.context["detail"] == "Error en fecha"  # el texto original se conserva (regla 3)


@pytest.mark.asyncio
@patch("core.agent.dedup_recovery.agent.CsvTransaction")
@patch("core.agent.dedup_recovery.agent.invoke_recovery_agent")
@patch("core.agent.dedup_recovery.agent.retrieve_relevant_episodes")
async def test_dedup_recovery_node_non_autorepairable_defers_to_human_review(
    mock_retrieve,
    mock_invoke,
    mock_tx_cls,
):
    """
    Verifica que ante una decisión ambigua o manual_review:
      - NO intente autorreparar ni abrir transacciones sobre el CSV.
      - Sume la decisión al context del error, sin errores de autorreparación.
    """
    mock_retrieve.return_value = []
    decision = RecoveryDecision(
        diagnosis="Conflicto de años ambiguo",
        confidence="low",
        is_ambiguous=True,
        strategy="manual_review",
        target_column="date",
        reasoning="Requiere juicio humano",
    )
    mock_invoke.return_value = decision

    state = {
        "node_errors": {"Deduplicate": _dedup_error("Fallo ambiguo")},
        "source_name": "crossref",
        "generic_source_csv_path": "/tmp/test.csv",
    }

    res = await dedup_recovery_node(state)

    mock_tx_cls.assert_not_called()
    err = res["node_errors"]["Deduplicate"]
    assert err.context["recovery_decision"]["strategy"] == "manual_review"
    assert "auto_repair_errors" not in err.context
