"""
Formularios y permisos de los HITL reales del pipeline (D6, D7, D9).

Estos tests importan `core` a propósito: si un HITL nuevo usa un tipo de campo
que la macro de formularios no soporta, o un `kind` sin permiso mapeado, fallan
antes de que llegue a la web.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from apps.api.import_flows import coerce_form_values, file_fields, validate_values
from apps.web.hitl_forms import UUID_PATTERN, form_fields, render_markdown
from core.nodes.dedup_review import manual_csv_fields
from core.nodes.dspace_target_node import ChangeCollectionFields
from core.nodes.source_to_generic.node import RegexFields
from core.utils.hitl import HitlOption
from packages.platform.approvals.models import KIND_PERMISSIONS, UNMAPPED_KIND_PERMISSION, required_permission

# Campos de `provide_manual_csv` (el modelo se arma por ejecución; las copias solo las usa su validador)
ManualCsvFields = manual_csv_fields({"csv_file2": ""}, "csv_file2")

FIELD_MODELS = [ManualCsvFields, ChangeCollectionFields, RegexFields]
CORE_DIR = Path(__file__).resolve().parents[3] / "core"


def _schema(model) -> dict:
    return HitlOption(id="x", label="x", fields=model).fields_schema


@pytest.mark.parametrize("model", FIELD_MODELS, ids=lambda m: m.__name__)
def test_every_hitl_field_has_a_widget(model):
    fields = form_fields(_schema(model))
    assert fields
    assert all(f.widget != "unsupported" for f in fields), [(f.name, f.widget) for f in fields]


def test_widgets_of_the_current_fields():
    # csv_path se sube como archivo (D9); target elige qué copia reemplaza
    assert [f.widget for f in form_fields(_schema(ManualCsvFields))] == ["file", "select"]
    assert [f.widget for f in form_fields(_schema(ChangeCollectionFields))] == ["uuid"]
    assert [f.widget for f in form_fields(_schema(RegexFields))] == ["text"]
    assert file_fields(_schema(ManualCsvFields)) == ["csv_path"]


@pytest.mark.xfail(
    strict=True,
    reason="develop reemplazó dedup_error_review y dspace_target_review por el error_review genérico; "
    "su permiso se define en la spec 015 (adaptar la plataforma al contrato de errores)",
)
def test_every_hitl_kind_in_core_has_a_permission():
    """Recorre el código de core buscando `HitlRequest(kind=...)`: todo kind tiene que estar mapeado."""
    pattern = re.compile(r"HitlRequest\(\s*kind=\"([a-z_]+)\"", re.S)
    kinds = {kind for path in CORE_DIR.rglob("*.py") if path.name != "graph_plan.py"
             for kind in pattern.findall(path.read_text(encoding="utf-8"))}
    assert kinds == set(KIND_PERMISSIONS)


def test_unmapped_kind_is_reserved_to_admins():
    assert required_permission("nuevo_hitl") == UNMAPPED_KIND_PERMISSION


def test_form_values_are_coerced_and_validated():
    schema = _schema(ChangeCollectionFields)
    values = coerce_form_values(schema, {"collection": " 556c4151-fbb8-4b3a-84b5-d2a8eb12a19f "})
    assert values == {"collection": "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"}
    assert validate_values(schema, values) == []
    errors = validate_values(schema, coerce_form_values(schema, {"collection": "no-es-uuid"}))
    assert errors and "UUID de la colección destino" in errors[0]


def test_required_fields_and_options_without_fields():
    assert validate_values(_schema(RegexFields), coerce_form_values(_schema(RegexFields), {"regex": ""}))
    assert validate_values(None, {}) == []
    assert validate_values(None, {"x": 1}) == ["Esta opción no lleva campos."]


def test_markdown_escapes_raw_html():
    html = render_markdown("**hola** <script>alert(1)</script> [x](javascript:alert(1))")
    assert "<strong>hola</strong>" in html
    assert "<script>" not in html
    assert 'href="javascript:' not in html


def test_uuid_pattern_matches_jsonschema_uuid_format():
    schema = _schema(ChangeCollectionFields)
    with_hyphens = "556c4151-fbb8-4b3a-84b5-d2a8eb12a19f"
    without_hyphens = "556c4151fbb84b3a84b5d2a8eb12a19f"
    assert re.fullmatch(UUID_PATTERN, with_hyphens) and validate_values(schema, {"collection": with_hyphens}) == []
    assert re.fullmatch(UUID_PATTERN, without_hyphens) is None and validate_values(schema, {"collection": without_hyphens})
