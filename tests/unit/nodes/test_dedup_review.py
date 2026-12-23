"""
Tests de `packages/bulk_import/nodes/dedup_review.py`: opciones y evidencia de `ErrorReview[Deduplicate]` sin agente.

El flujo completo (interrupt, reanudación y reintento) está en
`tests/unit/test_hitl_resume_determinism.py` y `tests/unit/errors/test_escalation_graph.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from packages.bulk_import.errors.report import build_error
from packages.bulk_import.nodes.dedup_review import (
    DEDUP_REVIEW_OPTIONS,
    ManualCsvOption,
    dedup_rejection_presenter,
    manual_csv_fields,
)

_CSV = "id,title,author,date,type\n1,Uno,Perez,2020,Articulo\n2,Dos,Gomez,2021,Articulo\n"


@pytest.fixture
def copies(tmp_path):
    paths = {"csv_file1": tmp_path / "dedup_sedici.csv", "csv_file2": tmp_path / "dedup_source.csv"}
    for path in paths.values():
        path.write_text(_CSV, encoding="utf-8")
    return {target: str(path) for target, path in paths.items()}


def _manual(tmp_path, content: str) -> str:
    path = tmp_path / "manual.csv"
    path.write_text(content, encoding="utf-8")
    return str(path)


def _rejection(file="csv_file2", row=2, field="title"):
    return build_error(
        "DEDUP_DATA_REJECTED", "Deduplicate", "Rechazado",
        backend_message=f"En {file} (fila {row}): el campo obligatorio '{field}' no puede estar vacío.",
        file=file, row=row, field=field,
    )


class TestManualCsvFields:

    def test_valid_csv_with_the_same_ids_is_accepted(self, tmp_path, copies):
        fields = manual_csv_fields(copies, "csv_file2")
        values = fields.model_validate({"csv_path": _manual(tmp_path, _CSV.replace("Dos", "Dos bis"))})
        assert values.target == "csv_file2"

    def test_reordered_rows_are_accepted(self, tmp_path, copies):
        header, first, second = _CSV.strip().split("\n")
        fields = manual_csv_fields(copies, "csv_file2")
        fields.model_validate({"csv_path": _manual(tmp_path, "\n".join([header, second, first]) + "\n")})

    @pytest.mark.parametrize("content, message", [
        (_CSV.replace("\n2,", "\n3,"), "mismos 'id'"),                     # un id ajeno
        (_CSV.rsplit("2,Dos", 1)[0], "mismos 'id'"),                     # falta un ítem: se importaría sin deduplicar
        (_CSV.replace("Gomez", "de la"), "no contiene autores válidos"),  # sigue sin pasar el backend
        ("id;title\n1;x\n", "faltan las columnas obligatorias"),
    ])
    def test_invalid_csv_is_rejected_with_a_reason(self, tmp_path, copies, content, message):
        fields = manual_csv_fields(copies, "csv_file2")
        with pytest.raises(ValidationError, match=message):
            fields.model_validate({"csv_path": _manual(tmp_path, content)})

    def test_sedici_copy_can_change_its_ids(self, tmp_path, copies):
        """La copia de SEDICI no se reconcilia: solo tiene que pasar la validación del backend."""
        fields = manual_csv_fields(copies, "csv_file1")
        fields.model_validate({"csv_path": _manual(tmp_path, _CSV.replace("\n2,", "\n99,"))})

    def test_missing_file(self, tmp_path, copies):
        with pytest.raises(ValidationError, match="no existe"):
            manual_csv_fields(copies, "csv_file2").model_validate({"csv_path": str(tmp_path / "x.csv")})


class TestManualCsvOption:

    def test_default_target_is_the_rejected_file(self, copies):
        state = {"dedup_source_csv_path": copies["csv_file2"], "dedup_sedici_csv_path": copies["csv_file1"]}
        option = ManualCsvOption().option_for(_rejection(file="csv_file1"), state)
        assert option.fields.model_fields["target"].default == "csv_file1"
        assert ManualCsvOption.option.fields is None, "la opción compartida no se modifica"

    def test_every_replaced_copy_is_kept(self, copies, tmp_path):
        """Dos correcciones seguidas conservan las dos copias anteriores: permiten revisar qué se envió en cada intento."""
        state = {"dedup_source_csv_path": copies["csv_file2"], "dedup_sedici_csv_path": copies["csv_file1"]}
        sent = Path(copies["csv_file2"])
        versions = [sent.read_text()]
        for title in ("Dos bis", "Dos ter"):
            versions.append(_CSV.replace("Dos", title))
            values = {"csv_path": _manual(tmp_path, versions[-1]), "target": "csv_file2"}
            ManualCsvOption().apply(_rejection(), values, state)

        assert sent.read_text() == versions[2]
        backups = [sent.with_name(f"{sent.stem}.bak-{number}{sent.suffix}").read_text() for number in (1, 2)]
        assert backups == versions[:2]

    def test_options_are_offered_without_an_agent_decision(self):
        assert [handler.option.id for handler in DEDUP_REVIEW_OPTIONS] == ["provide_manual_csv"]
        assert all(handler.available(_rejection(), {}) for handler in DEDUP_REVIEW_OPTIONS)


class TestPresenter:

    def test_shows_the_rejected_row_as_sent(self, copies):
        state = {"dedup_source_csv_path": copies["csv_file2"]}
        blocks = dedup_rejection_presenter(_rejection(row=2), state)
        table = next(block for block in blocks if block.type == "table")
        assert ["title", "Dos"] in table.rows

    def test_row_outside_the_file_still_shows_the_message(self, copies):
        state = {"dedup_source_csv_path": copies["csv_file2"]}
        blocks = dedup_rejection_presenter(_rejection(row=50), state)
        assert [block.type for block in blocks] == ["key_value", "code"]

    def test_without_file_falls_back_to_key_value(self):
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "x", backend_message="Faltan metadatos obligatorios")
        blocks = dedup_rejection_presenter(err, {})
        assert blocks[0].title == "Detalle del error"
