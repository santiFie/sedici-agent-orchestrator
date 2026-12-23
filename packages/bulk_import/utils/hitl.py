"""
Contrato único de HITL (human-in-the-loop) basado en `interrupt()`.

Todos los nodos HITL del pipeline preguntan con un `HitlRequest` y reciben un
`HitlResponse`. Así, un frontend dibuja cualquier HITL con una sola vista
genérica, sin condicionales por tipo:

  - `evidence`: qué se le muestra al operador (vocabulario cerrado de bloques).
  - `options`:  qué puede elegir.
  - `fields_schema` de cada opción: qué datos tiene que completar (JSON Schema).

El esquema de los campos de cada opción se define una sola vez, como modelo
pydantic: de ese modelo sale el JSON Schema del payload y la validación de la
respuesta. La decisión de no usar `HITLRequest` de LangChain está en
docs/manejo_errores/decision_contrato_hitl.md.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Optional, Union

from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, computed_field, model_validator

HITL_SCHEMA_VERSION = "1"


# ---------------------------------------------------------------------------
# Evidencia: bloques visuales genéricos
# ---------------------------------------------------------------------------

class TextBlock(BaseModel):
    """Texto libre en markdown."""

    type: Literal["text"] = "text"
    title: str
    text: str


class KeyValueBlock(BaseModel):
    """Lista de pares etiqueta → valor."""

    type: Literal["key_value"] = "key_value"
    title: str
    items: dict[str, Union[str, int, float, bool, None]]


class TableBlock(BaseModel):
    """Tabla: cada fila tiene un valor por columna."""

    type: Literal["table"] = "table"
    title: str
    columns: list[str]
    rows: list[list[Any]]

    @model_validator(mode="after")
    def _rows_match_columns(self) -> "TableBlock":
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError("Todas las filas deben tener un valor por columna.")
        return self


class CodeBlock(BaseModel):
    """Fragmento de código o patrón (por ejemplo, un regex)."""

    type: Literal["code"] = "code"
    title: str
    code: str
    language: str = "text"


class DiffBlock(BaseModel):
    """Comparación antes / después."""

    type: Literal["diff"] = "diff"
    title: str
    before: str
    after: str


EvidenceBlock = Annotated[
    Union[TextBlock, KeyValueBlock, TableBlock, CodeBlock, DiffBlock],
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------
# Pregunta y respuesta
# ---------------------------------------------------------------------------

class HitlOption(BaseModel):
    """Una de las opciones que puede elegir el operador."""

    id: str
    label: str
    description: str = ""
    intent: Literal["primary", "neutral", "destructive"] = "neutral"  # solo estilo del botón
    fields: Optional[type[BaseModel]] = Field(default=None, exclude=True)  # campos que pide la opción

    @computed_field  # type: ignore[prop-decorator]
    @property
    def fields_schema(self) -> Optional[dict[str, Any]]:
        """JSON Schema de los campos de la opción (None si es solo un botón)."""
        return self.fields.model_json_schema() if self.fields else None


class HitlRequest(BaseModel):
    """Pregunta al operador. Es el valor que viaja en `interrupt()`."""

    schema_version: Literal["1"] = HITL_SCHEMA_VERSION
    kind: str       # identifica el HITL en logs y métricas; nunca para elegir la vista
    node: str       # nodo que pregunta
    title: str
    summary: str    # markdown
    severity: Literal["info", "warning", "error"] = "info"
    evidence: list[EvidenceBlock] = Field(default_factory=list)
    options: list[HitlOption] = Field(min_length=1)
    feedback: Optional[str] = None  # motivo del rechazo de la respuesta anterior

    @model_validator(mode="after")
    def _unique_option_ids(self) -> "HitlRequest":
        ids = [option.id for option in self.options]
        if len(ids) != len(set(ids)):
            raise ValueError(f"Las opciones de '{self.kind}' tienen ids repetidos: {ids}")
        return self

    def option(self, option_id: str) -> Optional[HitlOption]:
        """Devuelve la opción con ese id, o None si no existe."""
        return next((option for option in self.options if option.id == option_id), None)

    def to_payload(self) -> dict[str, Any]:
        """Payload JSON-serializable para `interrupt()`."""
        return self.model_dump(mode="json")


class HitlResponse(BaseModel):
    """Respuesta del operador, enviada con `Command(resume=...)`."""

    model_config = ConfigDict(extra="forbid")

    option_id: str
    values: dict[str, Any] = Field(default_factory=dict)


def hitl_json_schemas() -> dict[str, dict[str, Any]]:
    """JSON Schema de la pregunta y de la respuesta, para generar los tipos del frontend."""
    return {
        "request": HitlRequest.model_json_schema(mode="serialization"),
        "response": HitlResponse.model_json_schema(),
    }


# ---------------------------------------------------------------------------
# Pausa y validación
# ---------------------------------------------------------------------------

def validate_response(request: HitlRequest, raw: Any) -> HitlResponse | str:
    """
    Valida la respuesta contra la pregunta.

    Devuelve un `HitlResponse` con `values` normalizados (por ejemplo, un UUID en
    su forma canónica) o un mensaje que explica por qué la respuesta es inválida.
    """
    try:
        response = HitlResponse.model_validate(raw)
    except ValidationError:
        return 'La respuesta debe tener la forma {"option_id": "<id>", "values": {...}}.'

    option = request.option(response.option_id)
    if option is None:
        valid_ids = ", ".join(o.id for o in request.options)
        return f"La opción '{response.option_id}' no existe. Opciones válidas: {valid_ids}."

    if option.fields is None:
        if response.values:
            return f"La opción '{option.id}' no lleva campos."
        return response

    try:
        fields = option.fields.model_validate(response.values)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(str(p) for p in error['loc']) or 'values'}: {error['msg']}"
            for error in exc.errors()
        )
        return f"Campos inválidos para la opción '{option.id}': {detail}."
    return HitlResponse(option_id=option.id, values=fields.model_dump(mode="json"))


def ask_human(request: HitlRequest) -> HitlResponse:
    """
    Pausa con `interrupt()` hasta que el operador dé una respuesta válida.

    Si la respuesta no respeta el contrato, se vuelve a preguntar con el motivo
    en `feedback`, en lugar de lanzar una excepción (H8). Los `interrupt()` se
    llaman siempre en el mismo orden y sin condiciones previas que dependan de
    efectos externos, así que al reanudar LangGraph empareja cada respuesta con
    su pregunta (H3). El `interrupt()` no va dentro de un `try/except`.
    """
    current = request
    while True:
        result = validate_response(request, interrupt(current.to_payload()))
        if isinstance(result, HitlResponse):
            return result
        current = request.model_copy(update={"feedback": result})
