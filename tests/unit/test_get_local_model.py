import pytest
from unittest.mock import patch
from pydantic import BaseModel
import litellm
from litellm.exceptions import RateLimitError
from langchain_core.messages import HumanMessage, AIMessage
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.tools import tool

from packages.bulk_import.utils.get_local_model import (
    FallbackLLM,
    FallbackChatLiteLLMRouter,
    DEFAULT_GROQ_MODEL,
    DEFAULT_NVIDIA_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    _format_model_for_provider,
)


class DummyOutputSchema(BaseModel):
    summary: str
    confidence: float


@tool
def sample_calc_tool(x: int, y: int) -> int:
    """Calcula la suma de x e y."""
    return x + y


def test_format_model_for_provider():
    assert _format_model_for_provider("openai/gpt-oss-120b", "groq") == "groq/openai/gpt-oss-120b"
    assert _format_model_for_provider("groq/openai/gpt-oss-120b", "groq") == "groq/openai/gpt-oss-120b"
    assert _format_model_for_provider("nvidia/nemotron", "nvidia") == "nvidia_nim/nvidia/nemotron"
    assert _format_model_for_provider("nvidia_nim/meta/llama", "nvidia") == "nvidia_nim/meta/llama"
    assert _format_model_for_provider("openai/gpt-oss-20b", "openrouter") == "openrouter/openai/gpt-oss-20b"


def test_fallback_llm_instantiation():
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = "dummy-groq"
        mock_config.NVIDIA_API_KEY = "dummy-nvidia"
        mock_config.OPEN_ROUTER_API_KEY = "dummy-openrouter"

        fallback = FallbackLLM()
        resolved = fallback.resolve()

        assert isinstance(resolved, FallbackChatLiteLLMRouter)
        assert isinstance(resolved, BaseChatModel)
        assert resolved.resolve() is resolved


def test_fallback_llm_without_api_keys_raises_error():
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = ""
        mock_config.NVIDIA_API_KEY = ""
        mock_config.OPEN_ROUTER_API_KEY = ""

        with pytest.raises(RuntimeError, match="No hay API key de LLM disponible"):
            FallbackLLM()


def test_fallback_llm_bind_tools_and_resolve_with_tools():
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = "dummy-groq"
        mock_config.NVIDIA_API_KEY = ""
        mock_config.OPEN_ROUTER_API_KEY = ""

        fallback = FallbackLLM()
        bound_from_fallback = fallback.bind_tools([sample_calc_tool])
        resolved_with_tools = fallback.resolve_with_tools([sample_calc_tool])

        assert hasattr(bound_from_fallback, "invoke")
        assert hasattr(resolved_with_tools, "invoke")


def test_fallback_on_429_rate_limit_synchronous():
    """
    Verifica que si el proveedor primario falla con 429 RateLimitError,
    el Router de LiteLLM conmuta al siguiente proveedor sin lanzar excepción.
    """
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = "dummy-groq"
        mock_config.NVIDIA_API_KEY = "dummy-nvidia"
        mock_config.OPEN_ROUTER_API_KEY = ""

        fallback = FallbackLLM(
            groq_model="openai/gpt-oss-120b",
            nvidia_model="nvidia/nemotron-3.5-lightning-30b-a3b",
        )

        calls_received: list[str] = []

        def mock_completion(*args, **kwargs):
            model = kwargs.get("model", "")
            calls_received.append(model)
            if "groq" in model:
                raise RateLimitError(
                    message="Groq rate limit exceeded (429)",
                    llm_provider="groq",
                    model=model,
                    response=None,
                )
            return litellm.ModelResponse(
                choices=[{
                    "message": {
                        "content": "Respuesta exitosa desde NVIDIA NIM fallback",
                        "role": "assistant",
                    }
                }]
            )

        with patch("litellm.completion", side_effect=mock_completion):
            response = fallback.invoke([HumanMessage(content="Hola")])

            assert isinstance(response, AIMessage)
            assert response.content == "Respuesta exitosa desde NVIDIA NIM fallback"
            # Verificar que se intentó Groq primero y luego NVIDIA
            assert len(calls_received) == 2
            assert "groq" in calls_received[0]
            assert "nvidia" in calls_received[1]


@pytest.mark.asyncio
async def test_fallback_on_429_rate_limit_asynchronous():
    """
    Verifica que la conmutación por 429 funcione en llamadas asíncronas (.ainvoke).
    """
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = "dummy-groq"
        mock_config.NVIDIA_API_KEY = "dummy-nvidia"
        mock_config.OPEN_ROUTER_API_KEY = ""

        fallback = FallbackLLM(
            groq_model="openai/gpt-oss-120b",
            nvidia_model="nvidia/nemotron-3.5-lightning-30b-a3b",
        )

        calls_received: list[str] = []

        async def mock_acompletion(*args, **kwargs):
            model = kwargs.get("model", "")
            calls_received.append(model)
            if "groq" in model:
                raise RateLimitError(
                    message="Groq async rate limit exceeded (429)",
                    llm_provider="groq",
                    model=model,
                    response=None,
                )
            return litellm.ModelResponse(
                choices=[{
                    "message": {
                        "content": "Respuesta exitosa async desde NVIDIA NIM",
                        "role": "assistant",
                    }
                }]
            )

        with patch("litellm.acompletion", side_effect=mock_acompletion):
            response = await fallback.ainvoke([HumanMessage(content="Hola async")])

            assert isinstance(response, AIMessage)
            assert response.content == "Respuesta exitosa async desde NVIDIA NIM"
            assert len(calls_received) == 2
            assert "groq" in calls_received[0]
            assert "nvidia" in calls_received[1]


def test_structured_output_with_fallback_model():
    """
    Verifica que with_structured_output retorne el esquema Pydantic parseado.
    """
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = "dummy-groq"
        mock_config.NVIDIA_API_KEY = ""
        mock_config.OPEN_ROUTER_API_KEY = ""

        fallback = FallbackLLM()
        structured_model = fallback.with_structured_output(DummyOutputSchema)

        def mock_completion(*args, **kwargs):
            return litellm.ModelResponse(
                choices=[{
                    "message": {
                        "content": '{"summary": "Test exitoso", "confidence": 0.95}',
                        "role": "assistant",
                    }
                }]
            )

        with patch("litellm.completion", side_effect=mock_completion):
            result = structured_model.invoke([HumanMessage(content="Generar resumen")])

            assert isinstance(result, DummyOutputSchema)
            assert result.summary == "Test exitoso"
            assert result.confidence == 0.95


@pytest.fixture
def openrouter_llm():
    """FallbackLLM con OpenRouter como único proveedor."""
    with patch("packages.bulk_import.utils.get_local_model.config") as mock_config:
        mock_config.GROQ_API_KEY = ""
        mock_config.NVIDIA_API_KEY = ""
        mock_config.OPEN_ROUTER_API_KEY = "dummy-openrouter"
        yield FallbackLLM()


_PREFIXED_CALL = {
    "index": 0, "id": "c1", "type": "function",
    "function": {"name": "functions.DummyOutputSchema", "arguments": '{"summary": "ok", "confidence": 1}'},
}


def test_openrouter_skips_providers_that_ignore_tool_choice(openrouter_llm):
    """El ruteo llega al pedido, y la respuesta con el prefijo `functions.` se puede leer."""
    response = litellm.ModelResponse(choices=[{
        "message": {"role": "assistant", "content": None, "tool_calls": [_PREFIXED_CALL]},
    }])
    with patch("litellm.completion", return_value=response) as completion:
        result = openrouter_llm.with_structured_output(DummyOutputSchema, method="function_calling").invoke("Hola")

    assert result == DummyOutputSchema(summary="ok", confidence=1)
    routing = completion.call_args.kwargs["extra_body"]["provider"]
    assert "require_parameters" not in routing  # deja afuera a los proveedores que sí lo respetan
    assert {"amazon-bedrock", "coreweave", "nebius"} <= set(routing["ignore"])
    assert completion.call_args.kwargs["tool_choice"] == "required"
