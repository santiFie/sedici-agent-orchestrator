"""
Revisión humana de un CSV rechazado por el Deduplicador (`ErrorReview[Deduplicate]`).

El `PreDedupSanitizer` replica las reglas de validación del backend, así que un
`400` sobre un CSV (`DEDUP_DATA_REJECTED`) solo llega si la réplica y el backend
se desincronizaron. En ese caso no hay una corrección automática segura: el
operador ve la fila señalada y elige entre

  - `provide_manual_csv`: reemplazar la copia que se envía al Deduplicador por
    un CSV corregido, que se valida antes de aceptarlo (reglas del backend y,
    para `csv_file2`, los mismos `id` que la copia actual);
  - `abort` (genérica): cancelar la importación del lote.

La copia corregida solo cambia lo que se compara: los metadatos que se importan
salen de la fuente saneada (`sanitized_source_csv_path`).
"""

from __future__ import annotations

import csv
import logging
import os
import shutil
from typing import Any, Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.bulk_import.errors.contract import ErrorContract
from packages.bulk_import.errors.report import clear_error
from packages.bulk_import.errors.review import OptionHandler, key_value_presenter
from packages.bulk_import.nodes.dedup_input_rules import validate_file
from packages.bulk_import.nodes.dedup_node import dedup_input_path
from packages.bulk_import.utils.hitl import CodeBlock, EvidenceBlock, HitlOption, KeyValueBlock, TableBlock

logger = logging.getLogger(__name__)

_NODE = "Deduplicate"
_TARGETS = ("csv_file1", "csv_file2")
_TARGET_LABEL = {"csv_file1": "SEDICI (csv_file1)", "csv_file2": "ítems a importar (csv_file2)"}
_CELL_PREVIEW = 200


def _read_ids(path: str) -> list[str]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [(row.get("id") or "").strip() for row in csv.DictReader(fh)]


def _target_of(err: ErrorContract) -> Literal["csv_file1", "csv_file2"]:
    target = err.context.get("file")
    return target if target in _TARGETS else "csv_file2"


# ---------------------------------------------------------------------------
# Opción provide_manual_csv
# ---------------------------------------------------------------------------

def manual_csv_fields(
    copies: Mapping[str, str], default_target: Literal["csv_file1", "csv_file2"],
) -> type[BaseModel]:
    """
    Campos de `provide_manual_csv`, ligados a las copias de esta ejecución.

    La validación corre al recibir la respuesta: si el CSV no sirve, `ask_human`
    vuelve a preguntar con el motivo y la copia actual no se toca.
    """

    class ManualCsvFields(BaseModel):
        model_config = ConfigDict(extra="forbid")

        # format "file-path": la plataforma web lo muestra como subida de archivo,
        # guarda el CSV en el workspace del run y responde con su ruta (D9)
        csv_path: str = Field(
            min_length=1, title="Ruta del CSV corregido", json_schema_extra={"format": "file-path"},
        )
        target: Literal["csv_file1", "csv_file2"] = Field(
            default=default_target, title="Archivo que reemplaza (csv_file1 = SEDICI, csv_file2 = ítems a importar)",
        )

        @model_validator(mode="after")
        def _validate_csv(self) -> "ManualCsvFields":
            if not os.path.isfile(self.csv_path):
                raise ValueError(f"El archivo '{self.csv_path}' no existe.")
            violations = validate_file(self.csv_path, self.target)
            if violations:
                more = f" (y {len(violations) - 1} error(es) más)" if len(violations) > 1 else ""
                raise ValueError(f"El CSV no pasa la validación del Deduplicador: {violations[0].message}{more}")
            if self.target == "csv_file2":
                expected, given = _read_ids(copies["csv_file2"]), _read_ids(self.csv_path)
                if sorted(given) != sorted(expected):
                    missing = sorted(set(expected) - set(given))[:5]
                    extra = sorted(set(given) - set(expected))[:5]
                    raise ValueError(
                        "El CSV tiene que conservar exactamente los mismos 'id' que la copia actual, para que "
                        f"cada ítem se pueda reconciliar (faltan: {missing}; sobran: {extra})."
                    )
            return self

    return ManualCsvFields


def _backup(path: str) -> str:
    """Guarda una copia de `path` como `<nombre>.bak-N<ext>`, sin pisar las anteriores."""
    stem, extension = os.path.splitext(path)
    number = 1
    while os.path.exists(backup := f"{stem}.bak-{number}{extension}"):
        number += 1
    shutil.copy(path, backup)
    return backup


class ManualCsvOption(OptionHandler[ErrorContract]):
    """Reemplaza la copia que se envía al Deduplicador por un CSV corregido y validado."""

    option = HitlOption(
        id="provide_manual_csv",
        label="Usar un CSV corregido manualmente",
        description=(
            "Reemplaza la copia que se envía al Deduplicador y reintenta. Solo cambia lo que se compara: "
            "los metadatos que se importan no cambian."
        ),
        intent="primary",
    )

    def option_for(self, subject: ErrorContract, state: Mapping[str, Any]) -> HitlOption:
        copies = {target: dedup_input_path(state, target) for target in _TARGETS}
        return self.option.model_copy(update={"fields": manual_csv_fields(copies, _target_of(subject))})

    def apply(self, subject: ErrorContract, values: dict[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        target = values["target"]
        destination = dedup_input_path(state, target)
        backup = _backup(destination)
        shutil.copy(values["csv_path"], destination)
        logger.info(
            "[ErrorReview[Deduplicate]] CSV manual '%s' copiado sobre '%s' (la copia anterior quedó en '%s').",
            values["csv_path"], destination, backup,
        )
        return clear_error(_NODE)


DEDUP_REVIEW_OPTIONS: list[OptionHandler[ErrorContract]] = [ManualCsvOption()]
"""Opciones propias de `ErrorReview[Deduplicate]` (`retry_later` y `abort` son genéricas)."""


# ---------------------------------------------------------------------------
# Presentador
# ---------------------------------------------------------------------------

def _rejected_row(path: str, row: int) -> Optional[tuple[list[str], list[str]]]:
    """Encabezado y celdas de la fila de datos `row` (empieza en 1) de una copia."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            for idx, cells in enumerate(reader, start=1):
                if idx == row:
                    return header, cells
    except (OSError, StopIteration, csv.Error) as exc:
        logger.warning("[ErrorReview[Deduplicate]] No se pudo leer la fila %s de '%s': %s", row, path, exc)
    return None


def _preview(value: str) -> str:
    return value if len(value) <= _CELL_PREVIEW else value[:_CELL_PREVIEW] + "…"


def dedup_rejection_presenter(err: ErrorContract, state: Mapping[str, Any]) -> list[EvidenceBlock]:
    """Evidencia de un CSV rechazado: archivo, fila y campo señalados, la fila tal como se envió y el mensaje."""
    target = err.context.get("file")
    if target not in _TARGETS:
        return key_value_presenter(err, state)

    copy_path = dedup_input_path(state, target)
    row = err.context.get("row")
    evidence: list[EvidenceBlock] = [
        KeyValueBlock(
            title="Rechazo del Deduplicador",
            items={
                "Archivo": _TARGET_LABEL[target],
                "Fila de datos": row,
                "Campo": err.context.get("field"),
                "Copia enviada": copy_path,
            },
        ),
    ]
    if isinstance(row, int):
        found = _rejected_row(copy_path, row)
        if found:
            header, cells = found
            cells = [*cells, *[""] * (len(header) - len(cells))][: len(header)]
            evidence.append(TableBlock(
                title=f"Fila {row} tal como se envió",
                columns=["Columna", "Valor"],
                rows=[[column, _preview(value)] for column, value in zip(header, cells)],
            ))
    evidence.append(CodeBlock(
        title="Mensaje del Deduplicador",
        code=err.context.get("backend_message") or err.context.get("detail") or err.message,
    ))
    return evidence
