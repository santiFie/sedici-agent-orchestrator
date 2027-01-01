"""
Tests del generador de SAF (`packages/transforms/saf.py`).

Referencia (spec 021, D8): el paquete que generaba el código anterior, guardado en
`tests/fixtures/saf_reference/`. Si un test de referencia falla, se corrige el generador, no la
referencia.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from packages.bulk_import.nodes.saf_node import generate_saf_to_import
from tests.fixtures.saf_reference.real_csvs import REAL_CSVS, package_hashes, write_subset

_REFERENCE = Path(__file__).parents[2] / "fixtures" / "saf_reference"


def write_saf(csv_path, output_dir):
    assert generate_saf_to_import({"sedici_ready_csv_path": str(csv_path), "saf_output_path": str(output_dir)}) == {}


def _files(package: Path) -> dict[str, bytes]:
    """Ruta relativa → contenido de cada archivo del paquete."""
    return {path.relative_to(package).as_posix(): path.read_bytes() for path in package.rglob("*") if path.is_file()}


class TestReference:
    """Los lotes que no caen en un defecto generan el mismo paquete que antes, byte a byte (SC-003)."""

    def test_synthetic_package(self, tmp_path: Path):
        shutil.copy(_REFERENCE / "artículo.pdf", tmp_path)
        write_saf(_REFERENCE / "input.csv", tmp_path / "saf")
        assert _files(tmp_path / "saf") == _files(_REFERENCE / "expected")

    @pytest.mark.parametrize("name", REAL_CSVS)
    def test_real_csv(self, name: str, tmp_path: Path):
        write_saf(write_subset(name, tmp_path / "input.csv"), tmp_path / "saf")
        expected = json.loads((_REFERENCE / "real_packages.json").read_text(encoding="utf-8"))[name]
        assert package_hashes(tmp_path / "saf") == expected
