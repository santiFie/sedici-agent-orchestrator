"""
Texto de la respuesta de un LLM, independiente del proveedor.

`AIMessage.content` es un `str` o una lista de bloques. Con los proveedores del pipeline
(medido con llamadas reales a través de LiteLLM):

  - Groq (gpt-oss):          `str`.
  - NVIDIA y OpenRouter:     lista `[{"type": "thinking", "thinking": "..."},
                                     {"type": "text", "text": "..."}]`. Cuando el modelo
                             solo llama a una tool, la lista trae únicamente el bloque
                             `thinking`; si se queda sin tokens razonando, tampoco hay `text`.

Leer `.content` como texto (`.strip()`, `isinstance(..., str)`) funciona solo con Groq. Un
fallback a NVIDIA u OpenRouter, que se activa justo cuando Groq devuelve 429, rompía el nodo
o descartaba en silencio una respuesta válida.
"""

from __future__ import annotations

from typing import Any

# Bloques que son el texto de la respuesta; el resto (`thinking`, `reasoning`, `tool_use`, ...)
# no lo es y se ignora
_TEXT_BLOCK_TYPES = {"text", "output_text"}


def message_text(content: Any) -> str:
    """
    Texto de `AIMessage.content`: un `str` queda igual; de una lista se concatenan los bloques de
    texto (y los `str` sueltos) y se descarta el razonamiento y las llamadas a tools.

    Devuelve "" si no hay texto (sin contenido, solo `thinking` o solo llamadas a tools).
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)

    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            block_type = block.get("type")
            text = block.get("text")
            if isinstance(text, str) and (block_type in _TEXT_BLOCK_TYPES or block_type is None):
                parts.append(text)
    return "".join(parts)
