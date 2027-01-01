"""
Tests unitarios para el nodo MetadataCorrections (packages/bulk_import/nodes/correction_node.py).
"""

import csv
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest

from packages.bulk_import.nodes.correction_node import metadata_corrections
from packages.bulk_import.nodes.saf_node import generate_saf_to_import
from packages.transforms.errors import CsvReadError
from tests.fixtures.saf_reference.real_csvs import DATA_DIR

_REFERENCE = Path(__file__).parents[2] / "fixtures" / "metadata_corrections"


class TestMetadataCorrectionsNode:
    """Verifica la aplicación de correcciones programáticas por repositorio."""

    def test_missing_csv(self, tmp_path):
        state = {
            "sedici_ready_csv_path": str(tmp_path / "inexistente.csv"),
            "source_name": "scopus",
        }
        with pytest.raises(CsvReadError, match="No existe el CSV"):
            metadata_corrections(state)

    def test_generic_corrections_normalizes_language_and_separators(self, tmp_path):
        csv_file = tmp_path / "sedici_ready.csv"
        # Usamos '|' que debe ser normalizado a '||'
        df = pd.DataFrame([
            {
                "dc.title[es]": "Mi Articulo",
                "sedici.creator.person[es]": "Perez, Juan|Gomez, Maria",
                "dc.language": "Spanish",
            }
        ])
        df.to_csv(csv_file, index=False)

        state = {
            "sedici_ready_csv_path": str(csv_file),
            "source_name": "generic_repo",
        }

        res = metadata_corrections(state)
        assert res == {}

        df_corrected = pd.read_csv(csv_file)
        assert df_corrected.iloc[0]["dc.language"] == "es"
        # Separador normalizado a ||
        assert df_corrected.iloc[0]["sedici.creator.person[es]"] == "Perez, Juan||Gomez, Maria"

    def test_scopus_corrections_applied(self, tmp_path):
        """Verifica que las reglas de SCOPUS procesen autores y lugar."""
        csv_file = tmp_path / "scopus_ready.csv"
        # Lista con más de 30 autores ficticios separados por ||| (legacy de scopus)
        autores = "|||".join([f"Autor {i}" for i in range(35)])
        df = pd.DataFrame([
            {
                "dc.title[es]": "Scopus Paper",
                "sedici.creator.person[es]": autores,
                "autores_unlp_nombre": "Autor 1||Autor 2",
                "dc.language": "English",
            }
        ])
        df.to_csv(csv_file, index=False)

        state = {
            "sedici_ready_csv_path": str(csv_file),
            "source_name": "scopus",
        }

        metadata_corrections(state)

        df_corrected = pd.read_csv(csv_file)
        assert df_corrected.iloc[0]["dc.language"] == "en"
        # Debe haber conservado solo los autores UNLP porque superó los 30
        autores_finales = df_corrected.iloc[0]["sedici.creator.person[es]"]
        assert "Autor 1" in autores_finales
        assert "Autor 34" not in autores_finales


class TestCorrectorsReference:
    """Los correctores dan lo mismo que antes de la spec 021 (FR-010). La referencia no se regenera."""

    @pytest.mark.parametrize("source_name", ["generic", "scopus"])
    def test_same_output_as_before(self, source_name: str, tmp_path: Path):
        csv_path = tmp_path / "sedici_ready.csv"
        shutil.copy(_REFERENCE / "input.csv", csv_path)

        metadata_corrections({"sedici_ready_csv_path": str(csv_path), "source_name": source_name})

        assert csv_path.read_bytes() == (_REFERENCE / f"expected_{source_name}.csv").read_bytes()


def _read(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file, restval=""))


class TestValuesAreKept:
    """El nodo lee el CSV como texto: lo que no corrige una regla queda como está (FR-004)."""

    _ROWS = [
        {"dc.title": "A", "dc.date.issued": "2024", "sedici.identifier.issn": "01234567", "full": "true"},
        {"dc.title": "NA", "dc.date.issued": "", "sedici.identifier.issn": "00123456", "full": ""},
        {"dc.title": "nan", "dc.date.issued": "1999", "sedici.identifier.issn": "", "full": "false"},
    ]

    @pytest.fixture
    def csv_path(self, tmp_path: Path) -> Path:
        path = tmp_path / "sedici_ready.csv"
        with open(path, "w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(self._ROWS[0]))
            writer.writeheader()
            writer.writerows(self._ROWS)
        return path

    @pytest.mark.parametrize("source_name", ["generic", "scopus"])
    def test_years_zeros_and_literal_texts(self, csv_path: Path, source_name: str):
        metadata_corrections({"sedici_ready_csv_path": str(csv_path), "source_name": source_name})
        assert _read(csv_path) == self._ROWS

    def test_scopus_rules_do_not_treat_nan_as_empty(self, tmp_path: Path):
        path = tmp_path / "sedici_ready.csv"
        path.write_text(
            "sedici.creator.person,autores_unlp_nombre,mods.originInfo.place[es]\nPérez,UNLP,nan\nGómez,nan,\n",
            encoding="utf-8",
        )
        metadata_corrections({"sedici_ready_csv_path": str(path), "source_name": "scopus"})
        assert [row["mods.originInfo.place[es]"] for row in _read(path)] == ["nan", "nan"]

    def test_corrections_and_saf_keep_the_values(self, csv_path: Path, tmp_path: Path):
        """Las dos etapas seguidas: el año y el ISSN del paquete son los del CSV (defectos 1 y 2)."""
        state = {"sedici_ready_csv_path": str(csv_path), "saf_output_path": str(tmp_path / "saf"), "source_name": "x"}
        metadata_corrections(state)
        generate_saf_to_import(state)
        values = [
            sorted(node.text for path in item.glob("*.xml") for node in ET.parse(path).iter("dcvalue"))
            for item in sorted((tmp_path / "saf").iterdir())
        ]
        assert values == [["01234567", "2024", "A"], ["00123456", "NA"], ["1999", "nan"]]

    def test_real_export(self, tmp_path: Path):
        """
        Export real de 500 ítems. Las únicas celdas que cambian son las que tienen un `|` suelto o `|||`, y
        las de `dc.language`: son las dos reglas genéricas.
        """
        original = DATA_DIR / "repository" / "export_10915_all.csv"
        corrected = tmp_path / "sedici_ready.csv"
        shutil.copy(original, corrected)
        metadata_corrections({"sedici_ready_csv_path": str(corrected), "source_name": "generic"})

        before, after = _read(original), _read(corrected)
        assert len(after) == 500
        changed = Counter(
            column for old, new in zip(before, after) for column in old
            # Los saltos de línea quedan como "\n", igual que en el paquete SAF
            if old[column].replace("\r\n", "\n") != new[column]
            and not column.startswith("dc.language") and "|" not in old[column].replace("||", "")
        )
        assert changed == Counter()

    @pytest.mark.parametrize("content", [
        "dc.title,dc.type\nA,x,1\nB,y,2\n",  # todas las filas: pandas descartaba el título y corría el resto
        "dc.title,dc.type\nA,x\nB,y,2\n",
    ])
    def test_row_with_extra_cells_is_an_error(self, tmp_path: Path, content: str):
        path = tmp_path / "sedici_ready.csv"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(CsvReadError, match="3 celdas y el encabezado, 2"):
            metadata_corrections({"sedici_ready_csv_path": str(path), "source_name": "x"})
        assert path.read_text(encoding="utf-8") == content

    def test_control_characters_reach_the_saf_step(self, tmp_path: Path):
        """Pandas cortaba el texto en un NUL. Ahora llega entero al SAF, que lo limpia y avisa."""
        path = tmp_path / "sedici_ready.csv"
        path.write_text("dc.title,dc.type\nTi\0tulo,x\n", encoding="utf-8")
        metadata_corrections({"sedici_ready_csv_path": str(path), "source_name": "x"})
        assert _read(path) == [{"dc.title": "Ti\0tulo", "dc.type": "x"}]

    def test_repeated_columns_keep_their_name(self, tmp_path: Path):
        """Pandas renombraba la segunda a `dc.title.1`, que el SAF lee como calificador."""
        path = tmp_path / "sedici_ready.csv"
        path.write_text("dc.title,dc.title,dc.language\nA|B,C,Spanish\n", encoding="utf-8")
        metadata_corrections({"sedici_ready_csv_path": str(path), "source_name": "x"})
        assert path.read_text(encoding="utf-8") == "dc.title,dc.title,dc.language\nA||B,C,es\n"
