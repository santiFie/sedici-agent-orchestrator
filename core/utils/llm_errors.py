"""
Errores de la capa de LLM: la excepción propia y cómo reconocer que no hay LLM disponible.

No importa `get_local_model`: así los clasificadores de errores y los nodos los usan sin
cargar los proveedores.
"""

from litellm.types.router import RouterRateLimitError
from openai import BadRequestError, OpenAIError


class LLMNotConfiguredError(RuntimeError):
    """No hay ninguna API key de LLM configurada: no se puede armar el fallback."""


# LiteLLM traduce los errores de todos los proveedores a subclases de `OpenAIError`. Cuando todos
# los modelos están en cooldown, el Router lanza `RouterRateLimitError`, que es un `ValueError`.
LLM_ERRORS = (OpenAIError, RouterRateLimitError, LLMNotConfiguredError)


def is_llm_unavailable(exc: BaseException) -> bool:
    """
    Si ningún proveedor del fallback puede responder, sin importar qué se le pida.

    Un 400 queda afuera: rechaza ese pedido en particular (por ejemplo, un registro demasiado
    largo) y otro pedido puede funcionar.
    """
    return isinstance(exc, LLM_ERRORS) and not isinstance(exc, BadRequestError)
