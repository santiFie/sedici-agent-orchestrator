import logging
from typing import Any, Mapping

from langchain_core.outputs import ChatResult
from litellm import Router
from langchain_litellm import ChatLiteLLMRouter
from langchain_openai import ChatOpenAI
from langchain_groq import ChatGroq
from langchain_nvidia import ChatNVIDIA

from packages.bulk_import.utils.config import config
from packages.bulk_import.utils.llm_errors import LLMNotConfiguredError

logger = logging.getLogger(__name__)

_TIMEOUT_SEGUNDOS = 60.0

# Modelos por defecto por proveedor cuando no se especifica ninguno.
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-oss-20b"

# OpenRouter reparte cada pedido entre varios proveedores, y no todos respetan `tool_choice` aunque lo
# declaren. Medido con gpt-oss-20b y gpt-oss-120b (diciembre de 2026):
#   - amazon-bedrock, coreweave, nebius: ignoran `tool_choice` y contestan con texto
#   - groq: cambia el nombre de la tool (y además ya es el proveedor primario)
#   - darkbloom: rechaza los esquemas con campos opcionales (`anyOf`)
#   - together: no ofrece gpt-oss-120b sin un endpoint dedicado
#   - deepinfra: lo respeta, pero OpenRouter lo elige siempre que se pide `tool_choice="required"` y,
#     si está saturado, devuelve el 429 sin probar con otro
# No agregar `require_parameters`: descarta a AkashML, Parasail y PrimeIntellect, que sí lo respetan.
_OPENROUTER_ROUTING: dict[str, Any] = {
    "ignore": ["amazon-bedrock", "coreweave", "nebius", "groq", "darkbloom", "together", "deepinfra"],
}

# gpt-oss nombra las tools como `functions.X` en su formato interno y a veces el proveedor no lo limpia:
# con el prefijo, el nombre no coincide con ninguna tool
_TOOL_NAMESPACE = "functions."


def _format_model_for_provider(model: str, provider: str) -> str:
    """
    Asegura que el nombre del modelo tenga el prefijo adecuado para LiteLLM.
    """
    if provider == "groq":
        return model if model.startswith("groq/") else f"groq/{model}"
    if provider == "nvidia":
        return model if model.startswith("nvidia_nim/") else f"nvidia_nim/{model}"
    if provider == "openrouter":
        return model if model.startswith("openrouter/") else f"openrouter/{model}"
    return model


def _get_local_model() -> ChatOpenAI:
    import httpx

    orchestrator_api_key = config.ORCHESTRATOR_LOCAL_API_KEY

    if not orchestrator_api_key:
        raise RuntimeError("Missing ORCHESTRATOR_API_KEY_LOCAL environment variable")

    auth_headers = {"X-API-Key": orchestrator_api_key}
    timeout = 1800.0

    # HTTP sync client
    sync_httpx_client = httpx.Client(headers=auth_headers, timeout=timeout)

    # HTTP async client
    async_httpx_client = httpx.AsyncClient(headers=auth_headers, timeout=timeout)

    model = ChatOpenAI(
        model="qwen3:30b",
        temperature=0,
        base_url=config.ORCHESTRATOR_BASE_URL_LOCAL,
        api_key="dummy",
        http_client=sync_httpx_client,                  # used by .invoke()
        http_async_client=async_httpx_client,           # used by .ainvoke()
    )

    return model


def get_local_model_with_tools(tools: list) -> Any:
    model = _get_local_model()
    return model.bind_tools(tools=tools)


class FallbackChatLiteLLMRouter(ChatLiteLLMRouter):
    """
    Subclase de ChatLiteLLMRouter que ofrece compatibilidad directa
    con la API de FallbackLLM (.resolve() y .resolve_with_tools()) y
    normaliza los nombres de las tools que devuelve el modelo.
    """

    def _create_chat_result(self, response: Mapping[str, Any], **params: Any) -> ChatResult:
        result = super()._create_chat_result(response, **params)
        for generation in result.generations:
            for call in getattr(generation.message, "tool_calls", []):
                call["name"] = call["name"].removeprefix(_TOOL_NAMESPACE)
        return result

    def resolve(self) -> "FallbackChatLiteLLMRouter":
        return self

    def resolve_with_tools(self, tools: list, **kwargs: Any) -> Any:
        return self.bind_tools(tools=tools, **kwargs)


class FallbackLLM:
    """
    LLM con fallback en cascada para errores 429 (rate limit), timeouts y 5xx
    gestionado mediante LiteLLM Router y ChatLiteLLMRouter.

    Orden de prioridad de proveedores:
      1. Groq       → DEFAULT_GROQ_MODEL
      2. NVIDIA     → DEFAULT_NVIDIA_MODEL
      3. OpenRouter → DEFAULT_OPENROUTER_MODEL

    Ante errores 429 o timeouts, conmuta inmediatamente al siguiente proveedor
    disponible (num_retries=0) y aplica un cooldown de 60 segundos sobre el proveedor
    saturado para evitar reintentos fallidos sucesivos.
    """

    def __init__(
        self,
        groq_model: str | None = None,
        nvidia_model: str | None = None,
        openrouter_model: str | None = None,
        temperature: float = 0.0,
        timeout: float = _TIMEOUT_SEGUNDOS,
        max_completion_tokens: int = 4096,
    ) -> None:
        self.groq_model = groq_model or DEFAULT_GROQ_MODEL
        self.nvidia_model = nvidia_model or DEFAULT_NVIDIA_MODEL
        self.openrouter_model = openrouter_model or DEFAULT_OPENROUTER_MODEL
        self.temperature = temperature
        self._timeout = timeout
        self.max_completion_tokens = max_completion_tokens

        self._router, self._primary_model = self._construir_router()
        self._llm = FallbackChatLiteLLMRouter(
            router=self._router,
            model_name=self._primary_model,
            temperature=self.temperature,
            max_tokens=self.max_completion_tokens,
        )

    def _construir_router(self) -> tuple[Router, str]:
        """
        Construye la lista de modelos y la matriz de fallbacks para el Router de LiteLLM,
        omitiendo aquellos proveedores cuyas API keys no estén configuradas.
        """
        model_list: list[dict[str, Any]] = []
        fallback_models: list[str] = []

        if config.GROQ_API_KEY:
            model_name = "groq_primary"
            model_list.append({
                "model_name": model_name,
                "litellm_params": {
                    "model": _format_model_for_provider(self.groq_model, "groq"),
                    "api_key": config.GROQ_API_KEY,
                    "timeout": self._timeout,
                    "temperature": self.temperature,
                    "max_tokens": self.max_completion_tokens,
                },
            })

        if config.NVIDIA_API_KEY:
            model_name = "nvidia_fallback" if model_list else "nvidia_primary"
            model_list.append({
                "model_name": model_name,
                "litellm_params": {
                    "model": _format_model_for_provider(self.nvidia_model, "nvidia"),
                    "api_key": config.NVIDIA_API_KEY,
                    "timeout": self._timeout,
                    "temperature": self.temperature,
                    "max_tokens": self.max_completion_tokens,
                },
            })
            if not model_name.endswith("_primary"):
                fallback_models.append(model_name)

        if config.OPEN_ROUTER_API_KEY:
            model_name = "openrouter_fallback" if model_list else "openrouter_primary"
            model_list.append({
                "model_name": model_name,
                "litellm_params": {
                    "model": _format_model_for_provider(self.openrouter_model, "openrouter"),
                    "api_key": config.OPEN_ROUTER_API_KEY,
                    "extra_body": {"provider": _OPENROUTER_ROUTING},
                    "timeout": self._timeout,
                    "temperature": self.temperature,
                    "max_tokens": self.max_completion_tokens,
                },
            })
            if not model_name.endswith("_primary"):
                fallback_models.append(model_name)

        if not model_list:
            raise LLMNotConfiguredError(
                "No hay API key de LLM disponible. "
                "Configurar GROQ_API_KEY, NVIDIA_API_KEY o OPEN_ROUTER_API_KEY."
            )

        primary_name = model_list[0]["model_name"]
        fallbacks = [{primary_name: fallback_models}] if fallback_models else []

        cadena = " → ".join(
            f"{m['model_name']}({m['litellm_params']['model']})"
            for m in model_list
        )
        logger.info("LiteLLM Router fallback chain: %s", cadena)

        router = Router(
            model_list=model_list,
            fallbacks=fallbacks,
            num_retries=0,       # Fallback inmediato ante 429/timeout sin reintentar localmente
            cooldown_time=60.0,  # Enfriar el modelo rate-limited durante 60 segundos
        )
        return router, primary_name

    def resolve(self) -> FallbackChatLiteLLMRouter:
        """Devuelve el modelo ChatLiteLLMRouter configurado."""
        return self._llm

    def resolve_with_tools(self, tools: list, **kwargs: Any) -> Any:
        """Vincula herramientas al modelo y lo retorna."""
        return self._llm.bind_tools(tools=tools, **kwargs)

    def bind_tools(self, tools: list, **kwargs: Any) -> Any:
        """Vincula herramientas directamente al modelo."""
        return self._llm.bind_tools(tools=tools, **kwargs)

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        """Devuelve el wrapper de salida estructurada."""
        return self._llm.with_structured_output(schema, **kwargs)

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        """Invoca el LLM sincrónicamente."""
        return self._llm.invoke(input, config=config, **kwargs)

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        """Invoca el LLM asincrónicamente."""
        return await self._llm.ainvoke(input, config=config, **kwargs)


def get_model(use_local: bool = False, provider: str = "groq", model: str = "llama-3.1-8b-instant") -> Any:
    """Returns the appropriate model instance based on the USE_LOCAL_MODEL flag."""
    if use_local:
        return _get_local_model()

    if provider == "groq":
        return ChatGroq(model=model, temperature=0)
    elif provider == "openrouter":
        return ChatOpenAI(
            model=model,
            api_key=config.OPEN_ROUTER_API_KEY,
            base_url=config.OPEN_ROUTER_BASE_URL,
            temperature=0,
        )
    elif provider == "nvidia":
        return ChatNVIDIA(
            model=model,
            api_key=config.NVIDIA_API_KEY,
            temperature=0.01,
            max_completion_tokens=4096,
        )
    else:
        raise ValueError(f"Unknown provider: {provider}")