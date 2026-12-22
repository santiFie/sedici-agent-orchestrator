"""
Del `HitlRequest` a HTML: campos de formulario y markdown (decisión D7).

Cada opción de un HITL puede pedir campos, descriptos con un JSON Schema
(`fields_schema`). En lugar de una librería de formularios en JS, se soporta el
subconjunto de JSON Schema que usan los HITL del pipeline. `form_fields()`
traduce cada propiedad a un widget; si aparece un tipo no soportado, el widget
es `"unsupported"` y el test `test_hitl_forms.py` (que recorre los HITL reales)
falla: así un HITL nuevo no llega a la web sin formulario.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup

FILE_PATH_FORMAT = "file-path"
UUID_PATTERN = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

# CommonMark con HTML deshabilitado: el HTML crudo del texto se escapa (sin XSS).
_markdown = MarkdownIt("commonmark", {"html": False})


def render_markdown(text: str | None) -> Markup:
    return Markup(_markdown.render(text or ""))  # noqa: S704 - html deshabilitado en el parser


@dataclass(frozen=True)
class FormField:
    name: str
    label: str
    widget: str                      # text | uuid | file | number | checkbox | select | unsupported
    required: bool
    description: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)  # minlength, maxlength, min, max, pattern...
    choices: list[str] = field(default_factory=list)


def _widget(prop: dict[str, Any]) -> str:
    kind = prop.get("type")
    if "enum" in prop:
        return "select"
    if kind == "string":
        fmt = prop.get("format")
        if fmt == FILE_PATH_FORMAT:
            return "file"
        if fmt == "uuid":
            return "uuid"
        if fmt in (None, ""):
            return "text"
        return "unsupported"
    if kind in ("integer", "number"):
        return "number"
    if kind == "boolean":
        return "checkbox"
    return "unsupported"


def form_fields(schema: dict[str, Any] | None) -> list[FormField]:
    """Campos de una opción, en el orden del schema."""
    if not schema:
        return []
    required = set(schema.get("required", []))
    fields: list[FormField] = []
    for name, prop in schema.get("properties", {}).items():
        widget = _widget(prop)
        attrs: dict[str, Any] = {}
        if "minLength" in prop:
            attrs["minlength"] = prop["minLength"]
        if "maxLength" in prop:
            attrs["maxlength"] = prop["maxLength"]
        if "minimum" in prop:
            attrs["min"] = prop["minimum"]
        if "maximum" in prop:
            attrs["max"] = prop["maximum"]
        if widget == "number" and prop.get("type") == "number":
            attrs["step"] = "any"
        if widget == "uuid":
            attrs["pattern"] = UUID_PATTERN
        fields.append(
            FormField(
                name=name,
                label=prop.get("title", name),
                widget=widget,
                required=name in required and widget != "checkbox",
                description=prop.get("description", ""),
                attrs=attrs,
                choices=[str(c) for c in prop.get("enum", [])],
            )
        )
    return fields
