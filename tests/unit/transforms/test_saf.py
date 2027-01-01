"""
Tests del generador de SAF (`packages/transforms/saf.py`, spec 021).

- **Referencia (D8):** el paquete que generaba el código anterior, en `tests/fixtures/saf_reference/`.
  Si uno de esos tests falla, se corrige el generador, no la referencia.
- **Valores:** lo que dice el CSV es lo que queda en el paquete. Incluye un test por cada defecto que
  corrigió la spec (SC-002) y un export real de 500 ítems.
- **Estructura:** esquemas, escape, adjuntos y `contents`.
- **Fallas:** cada una da `SafGenerationError` con un mensaje útil y no deja un paquete a medias.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pytest

import packages.transforms.saf as saf_module
from packages.transforms.errors import SafGenerationError
from packages.transforms.saf import write_saf
from tests.fixtures.saf_reference.real_csvs import DATA_DIR, REAL_CSVS, package_hashes, write_subset

_REFERENCE = Path(__file__).parents[2] / "fixtures" / "saf_reference"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def generate(tmp_path: Path):
    """Escribe `rows` (la primera es el encabezado) en un CSV, genera el SAF y devuelve su carpeta."""
    def run(*rows: list[str], output: Path | None = None) -> Path:
        csv_path = tmp_path / "input.csv"
        with open(csv_path, "w", encoding="utf-8", newline="") as file:
            csv.writer(file).writerows(rows)
        package = output or tmp_path / "saf"
        write_saf(str(csv_path), str(package))
        return package

    return run


def _values(path: Path) -> list[tuple[str, str]]:
    """(campo, valor) de cada metadato de un XML del paquete; el campo se escribe como en el CSV."""
    root = ET.parse(path).getroot()
    values = []
    for node in root.iter("dcvalue"):
        name = ".".join(filter(None, (root.get("schema", "dc"), node.get("element"), node.get("qualifier"))))
        language = node.get("language")
        values.append((f"{name}[{language}]" if language else name, node.text or ""))
    return values


def _item_values(item: Path) -> Counter:
    return Counter(value for path in item.glob("*.xml") for value in _values(path))


def _files(package: Path) -> dict[str, bytes]:
    """Ruta relativa → contenido de cada archivo del paquete."""
    return {path.relative_to(package).as_posix(): path.read_bytes() for path in package.rglob("*") if path.is_file()}


def _contents(item: Path) -> list[str]:
    return (item / "contents").read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------------------
# Referencia
# ---------------------------------------------------------------------------

class TestReference:
    """Los lotes que no caen en un defecto generan el mismo paquete que antes, byte a byte (SC-003)."""

    def test_synthetic_package(self, tmp_path: Path):
        shutil.copy(_REFERENCE / "artículo.pdf", tmp_path)
        assert write_saf(str(_REFERENCE / "input.csv"), str(tmp_path / "saf")) == 3
        assert _files(tmp_path / "saf") == _files(_REFERENCE / "expected")

    @pytest.mark.parametrize("name", REAL_CSVS)
    def test_real_csv(self, name: str, tmp_path: Path):
        write_saf(str(write_subset(name, tmp_path / "input.csv")), str(tmp_path / "saf"))
        expected = json.loads((_REFERENCE / "real_packages.json").read_text(encoding="utf-8"))[name]
        assert package_hashes(tmp_path / "saf") == expected


def test_real_export_keeps_every_value(tmp_path: Path):
    """
    Export real de 500 ítems, completo: cada valor está en su esquema, elemento, calificador e idioma, y
    no hay valores de más. El código anterior alteraba 503 (`true` → `True`, años).
    """
    csv_path = DATA_DIR / "repository" / "export_10915_all.csv"
    with open(csv_path, encoding="utf-8-sig", newline="") as file:
        header, *rows = list(csv.reader(file))

    assert write_saf(str(csv_path), str(tmp_path / "saf")) == len(rows) == 500

    differences = []
    for number, row in enumerate(rows, start=1):
        expected = Counter(
            # `campo[]` es un metadato sin idioma
                (column.removesuffix("[]"), re.sub(r"\r\n?", "\n", value).strip())
            for column, cell in zip(header, row) if "." in column
            for value in cell.split("||") if value.strip()
        )
        actual = _item_values(tmp_path / "saf" / f"item_{number:03d}")
        differences += [(number, *pair) for pair in ((expected - actual) + (actual - expected))]
    assert differences == []


# ---------------------------------------------------------------------------
# Valores: defectos 1 a 3 y 6 de la spec
# ---------------------------------------------------------------------------

class TestValues:

    def test_year_stays_an_integer_when_another_row_has_none(self, generate):
        package = generate(["dc.title", "dc.date.issued"], ["A", "2024"], ["B", ""])
        assert _values(package / "item_001" / "dublin_core.xml") == [("dc.title", "A"), ("dc.date.issued", "2024")]
        assert _values(package / "item_002" / "dublin_core.xml") == [("dc.title", "B")]

    @pytest.mark.parametrize("value", ["01234567", "NA", "nan", "None", "null", "true", "1e5", "2024.10", "-0"])
    def test_text_is_literal(self, generate, value: str):
        package = generate(["dc.identifier", "dc.title"], [value, "A"])
        assert ("dc.identifier", value) in _values(package / "item_001" / "dublin_core.xml")

    def test_invalid_xml_character_is_removed_with_a_warning(self, generate, caplog):
        with caplog.at_level(logging.WARNING):
            package = generate(["dc.title", "dc.type"], ["A", "Libro"], ["Ti\x0btu\x00lo\ufffe 😀", "Libro"])
        assert ("dc.title", "Titulo 😀") in _values(package / "item_002" / "dublin_core.xml")
        warnings = [record.getMessage() for record in caplog.records]
        assert len(warnings) == 1 and "item_002" in warnings[0] and "dc.title" in warnings[0]

    def test_each_field_is_written_only_in_its_schema(self, generate):
        package = generate(
            ["dc.title", "dcterms.issued", "sedici.type", "sedici2003.type"], ["A", "2024", "B", "C"],
        )
        item = package / "item_001"
        assert _values(item / "dublin_core.xml") == [("dc.title", "A")]
        assert _values(item / "metadata_dcterms.xml") == [("dcterms.issued", "2024")]
        assert _values(item / "metadata_sedici.xml") == [("sedici.type", "B")]
        assert _values(item / "metadata_sedici2003.xml") == [("sedici2003.type", "C")]

    def test_special_characters_are_escaped(self, generate):
        title = "x < y & y > z: \"comillas\", 'simples' y &amp; literal"
        package = generate(["dc.title[es]"], [title])
        assert _values(package / "item_001" / "dublin_core.xml") == [("dc.title[es]", title)]

    def test_xml_is_utf8_without_bom(self, generate):
        content = (generate(["dc.title"], ["García Ñandú"]) / "item_001" / "dublin_core.xml").read_bytes()
        assert not content.startswith(b"\xef\xbb\xbf")
        assert "García Ñandú" in content.decode("utf-8")

    def test_empty_values_between_separators_are_omitted(self, generate):
        package = generate(["dc.subject"], ["A || || B||"])
        assert _values(package / "item_001" / "dublin_core.xml") == [("dc.subject", "A"), ("dc.subject", "B")]


# ---------------------------------------------------------------------------
# Encabezado y filas
# ---------------------------------------------------------------------------

class TestHeaderAndRows:

    @pytest.mark.parametrize("column, field", [
        ("dc.title[pt-BR]", "dc.title[pt-BR]"),
        ("dc.title [es]", "dc.title[es]"),
        ("dc.title es", "dc.title[es]"),
        ("dc.title[]", "dc.title"),
    ])
    def test_language(self, generate, column: str, field: str):
        assert _values(generate([column], ["A"]) / "item_001" / "dublin_core.xml") == [(field, "A")]

    def test_quote_in_header_gives_a_valid_xml(self, generate):
        package = generate(['dc.ti"tle'], ["A"])
        assert _values(package / "item_001" / "dublin_core.xml") == [('dc.ti"tle', "A")]

    def test_index_columns_are_dropped(self, generate):
        package = generate(["Unnamed: 0", "", "dc.title"], ["0", "x", "A"])
        assert set(_files(package)) == {"item_001/contents", "item_001/dublin_core.xml"}

    def test_columns_without_element_are_omitted_with_one_warning(self, generate, caplog):
        with caplog.at_level(logging.WARNING):
            package = generate(["id", "collection", "dc.", "dc.title"], ["1", "10915/1", "x", "A"], ["2", "", "", "B"])
        assert set(_files(package)) == {f"item_00{n}/{name}" for n in (1, 2) for name in ("contents", "dublin_core.xml")}
        assert _values(package / "item_001" / "dublin_core.xml") == [("dc.title", "A")]
        warnings = [record.getMessage() for record in caplog.records]
        assert len(warnings) == 1 and "id, collection, dc." in warnings[0]

    def test_short_row_is_completed_with_empty_cells(self, generate):
        package = generate(["dc.title", "dc.type", "sedici.type"], ["A"], ["B", "Libro", "x"])
        assert _item_values(package / "item_001") == Counter([("dc.title", "A")])
        # Todos los ítems tienen un XML por esquema, aunque quede vacío
        assert (package / "item_001" / "metadata_sedici.xml").is_file()

    def test_blank_lines_are_not_items(self, tmp_path: Path):
        (tmp_path / "in.csv").write_text("\ufeffdc.title,dc.type\n\nA,Libro\n   \n\nB,Libro\n\n", encoding="utf-8")
        assert write_saf(str(tmp_path / "in.csv"), str(tmp_path / "saf")) == 2

    def test_more_than_999_items(self, generate):
        package = generate(["dc.title"], *([str(n)] for n in range(1, 1002)))
        assert len(list(package.iterdir())) == 1001
        assert _values(package / "item_1001" / "dublin_core.xml") == [("dc.title", "1001")]


# ---------------------------------------------------------------------------
# Adjuntos (defecto 5)
# ---------------------------------------------------------------------------

class TestAttachments:

    @staticmethod
    def _attach(base: Path, *names: str) -> None:
        for name in names:
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            (base / name).write_bytes(f"contenido de {name}".encode())

    def test_contents_matches_the_copied_files(self, generate, tmp_path: Path):
        self._attach(tmp_path, "uno.pdf", "dos.pdf")
        item = generate(["files", "dc.title"], ["uno.pdf || dos.pdf", "A"]) / "item_001"
        assert _contents(item) == ["uno.pdf", "dos.pdf"]
        assert (item / "uno.pdf").read_bytes() == b"contenido de uno.pdf"
        assert {path.name for path in item.iterdir()} == {"contents", "dublin_core.xml", "uno.pdf", "dos.pdf"}

    def test_without_attachments_contents_is_empty(self, generate):
        item = generate(["files", "dc.title"], ["", "A"]) / "item_001"
        assert (item / "contents").read_bytes() == b""

    def test_names_that_only_differ_in_accents_are_all_kept(self, generate, tmp_path: Path):
        self._attach(tmp_path, "año.pdf", "ano.pdf")
        item = generate(["files", "dc.title"], ["año.pdf||ano.pdf", "A"]) / "item_001"
        assert _contents(item) == ["ano.pdf", "ano_2.pdf"]
        assert (item / "ano.pdf").read_bytes() == "contenido de año.pdf".encode()
        assert (item / "ano_2.pdf").read_bytes() == b"contenido de ano.pdf"

    def test_subfolders(self, generate, tmp_path: Path):
        self._attach(tmp_path, "a/texto.pdf", "b/texto.pdf")
        item = generate(["files", "dc.title"], ["a/texto.pdf||b/texto.pdf", "A"]) / "item_001"
        assert _contents(item) == ["texto.pdf", "texto_2.pdf"]
        assert (item / "texto_2.pdf").read_bytes() == b"contenido de b/texto.pdf"

    @pytest.mark.parametrize("name, final", [
        ("contents", "contents_2"),
        ("dublin_core.xml", "dublin_core_2.xml"),
        ("metadata_dc.xml", "adjunto_metadata_dc.xml"),
    ])
    def test_reserved_names_do_not_overwrite_the_package_files(self, generate, tmp_path: Path, name, final):
        self._attach(tmp_path, f"pdfs/{name}")
        item = generate(["files", "dc.title"], [f"pdfs/{name}", "A"]) / "item_001"
        assert _contents(item) == [final]
        assert _values(item / "dublin_core.xml") == [("dc.title", "A")]

    def test_repeated_file_is_copied_once(self, generate, tmp_path: Path):
        self._attach(tmp_path, "a.pdf")
        item = generate(["files", "dc.title"], ["a.pdf||./a.pdf||a.pdf", "A"]) / "item_001"
        assert _contents(item) == ["a.pdf"]

    def test_accents_in_the_output_path(self, generate, tmp_path: Path):
        base = tmp_path / "importación año"
        self._attach(base, "a.pdf")
        item = generate(["files", "dc.title"], ["a.pdf", "A"], output=base / "saf") / "item_001"
        assert _contents(item) == ["a.pdf"]

    def test_name_without_ascii_characters(self, generate, tmp_path: Path):
        self._attach(tmp_path, "论文")
        item = generate(["files", "dc.title"], ["论文", "A"]) / "item_001"
        assert _contents(item) == ["adjunto"]


# ---------------------------------------------------------------------------
# Reemplazo del destino (defecto 4)
# ---------------------------------------------------------------------------

class TestDestination:

    def test_previous_items_are_removed(self, generate, tmp_path: Path):
        generate(["dc.title", "sedici.type"], ["A", "x"], ["B", "y"], ["C", "z"])
        package = generate(["dc.title"], ["Nuevo"])
        assert set(_files(package)) == {"item_001/contents", "item_001/dublin_core.xml"}
        assert not (tmp_path / "saf.tmp").exists()

    def test_leftovers_of_an_interrupted_run_are_removed(self, generate, tmp_path: Path):
        (tmp_path / "saf.tmp" / "item_009").mkdir(parents=True)
        assert [path.name for path in generate(["dc.title"], ["A"]).iterdir()] == ["item_001"]

    def test_missing_folders_are_created(self, generate, tmp_path: Path):
        assert (generate(["dc.title"], ["A"], output=tmp_path / "x" / "y" / "saf") / "item_001").is_dir()


# ---------------------------------------------------------------------------
# Fallas previstas e imprevistas (FR-011, FR-012)
# ---------------------------------------------------------------------------

class TestFailures:

    @pytest.fixture(autouse=True)
    def _nothing_left_behind(self, tmp_path: Path):
        """Ninguna falla deja el paquete ni el temporal."""
        yield
        assert not (tmp_path / "saf.tmp").exists()
        assert not [path for path in tmp_path.glob("saf/item_*") if path.is_dir()]

    def test_missing_csv(self, tmp_path: Path):
        with pytest.raises(SafGenerationError, match="No existe el CSV"):
            write_saf(str(tmp_path / "no.csv"), str(tmp_path / "saf"))

    @pytest.mark.parametrize("content", ["", "dc.title,dc.type\n", "\n\n", "dc.title\n\n  \n"])
    def test_csv_without_rows(self, tmp_path: Path, content: str):
        (tmp_path / "in.csv").write_text(content, encoding="utf-8")
        with pytest.raises(SafGenerationError, match="no tiene registros"):
            write_saf(str(tmp_path / "in.csv"), str(tmp_path / "saf"))

    def test_csv_is_not_utf8(self, tmp_path: Path):
        (tmp_path / "in.csv").write_bytes("dc.title\nAño\n".encode("latin-1"))
        with pytest.raises(SafGenerationError, match="No se pudo leer"):
            write_saf(str(tmp_path / "in.csv"), str(tmp_path / "saf"))

    def test_row_with_extra_cells_names_the_row(self, generate):
        with pytest.raises(SafGenerationError, match=r"fila 2 .*línea 3.* 3 celdas .* 2"):
            generate(["dc.title", "dc.type"], ["A", "Libro"], ["B", "Libro", "sobra"])

    @pytest.mark.parametrize("reference", ["falta.pdf", "carpeta", "nul\0o.pdf"])
    def test_missing_attachment_names_item_and_file(self, generate, tmp_path: Path, reference: str):
        (tmp_path / "carpeta").mkdir()
        with pytest.raises(SafGenerationError) as error:
            generate(["files", "dc.title"], ["", "A"], [reference, "B"])
        assert "item_002" in str(error.value) and reference in str(error.value)

    @pytest.mark.parametrize("kind", ["relative", "absolute", "symlink"])
    def test_attachment_outside_the_folder(self, generate, tmp_path: Path, kind: str):
        secret = tmp_path / "secreto.txt"
        secret.write_text("x")
        base = tmp_path / "run"
        base.mkdir()
        (base / "enlace.txt").symlink_to(secret)
        reference = {"relative": "../secreto.txt", "absolute": str(secret), "symlink": "enlace.txt"}[kind]
        with pytest.raises(SafGenerationError, match="item_001: .*fuera de la carpeta"):
            generate(["files", "dc.title"], [reference, "A"], output=base / "saf")
        assert not (base / "saf").exists() and not (base / "saf.tmp").exists()

    @pytest.mark.parametrize("existing", ["notas.txt", "item_001.txt", "otra/a.txt"])
    def test_foreign_content_is_not_deleted(self, generate, tmp_path: Path, existing: str):
        path = tmp_path / "saf" / existing
        path.parent.mkdir(parents=True)
        path.write_text("importante")
        with pytest.raises(SafGenerationError, match="no se borra"):
            generate(["dc.title"], ["A"])
        assert path.read_text() == "importante"

    def test_disk_error_keeps_the_cause(self, generate, monkeypatch):
        def full_disk(*args):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(saf_module, "_write_metadata", full_disk)
        with pytest.raises(SafGenerationError, match="item_001: .*No space left") as error:
            generate(["dc.title"], ["A"])
        assert isinstance(error.value.__cause__, OSError)

    def test_unexpected_error_is_not_translated(self, generate, monkeypatch):
        def bug(*args):
            raise ValueError("bug")

        monkeypatch.setattr(saf_module, "_write_metadata", bug)
        with pytest.raises(ValueError, match="bug"):
            generate(["dc.title"], ["A"])


def test_failure_keeps_the_previous_package(generate, tmp_path: Path):
    before = _files(generate(["dc.title"], ["A"], ["B"]))
    with pytest.raises(SafGenerationError):
        generate(["files", "dc.title"], ["", "Nuevo"], ["falta.pdf", "Otro"])
    assert _files(tmp_path / "saf") == before
    assert not (tmp_path / "saf.tmp").exists()


def test_failed_replacement_restores_the_previous_package(generate, monkeypatch, tmp_path: Path):
    before = _files(generate(["dc.title"], ["A"], ["B"]))
    rename = Path.rename

    def fail_on_staging(self: Path, target: Path) -> Path:
        if self.name == "saf.tmp":
            raise OSError(13, "Permission denied")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_on_staging)
    with pytest.raises(SafGenerationError, match="Permission denied"):
        generate(["dc.title"], ["Nuevo"])
    assert _files(tmp_path / "saf") == before
    assert not (tmp_path / "saf.tmp").exists() and not (tmp_path / "saf.old").exists()


def test_previous_package_that_cannot_be_deleted_does_not_damage_the_new_one(generate, monkeypatch, caplog):
    generate(["dc.title"], ["A"], ["B"])
    rmtree = shutil.rmtree

    def fail_on_previous(path, *args, **kwargs):
        if Path(path).name == "saf.old":
            raise OSError(13, "Permission denied")
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(saf_module.shutil, "rmtree", fail_on_previous)
    with caplog.at_level(logging.WARNING):
        package = generate(["dc.title"], ["Nuevo"])
    assert set(_files(package)) == {"item_001/contents", "item_001/dublin_core.xml"}
    assert "saf.old" in caplog.text
