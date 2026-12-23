"""
Tests unitarios para el nodo ValidateInputCSVs (packages/bulk_import/nodes/validation_node.py).

Cubre:
  - CSVs válidos de Source y SEDICI pasan sin error.
  - Archivos inexistentes o vacíos (0 bytes / 0 filas de datos) devuelven un `report` fatal
    (`INPUT_CSV_*`) sin lanzar (D24 de H4).
  - Source CSV sin título y sin DOI devuelve `INPUT_CSV_MISSING_COLUMNS`.
  - Source CSV sin título pero con DOI es aceptado sin error.
  - Source CSV sin ID genera automáticamente la columna 'id' autoincremental y actualiza 'source_csv_path'.
  - SEDICI CSV sin columnas requeridas (título o identificador) devuelve `INPUT_CSV_MISSING_COLUMNS`.
  - Ausencia de columnas habituales emite advertencia en el log.
  - El nodo no modifica el estado de entrada: solo devuelve el update.
"""

import os
import logging
import re

import pandas as pd
import pytest

from packages.bulk_import.nodes.validation_node import validate_input_csvs_node
from packages.bulk_import.state import State


def _assert_reported(updates: dict, code: str, message_pattern: str, file: str) -> None:
    """El nodo devolvió el `report` de un error fatal con ese code, sin lanzar (D24)."""
    termination = updates["termination"]
    assert (termination["kind"], termination["code"], termination["node"]) == ("fatal", code, "ValidateInputCSVs")
    assert re.search(message_pattern, termination["message"])
    assert termination["cause"].context["file"] == file


@pytest.fixture
def valid_source_csv(tmp_path):
    """Genera un CSV fuente válido con todas las columnas estándar."""
    csv_file = tmp_path / "valid_source.csv"
    df = pd.DataFrame([
        {
            "id": "item-1",
            "title": "Machine Learning in DSpace",
            "author": "Perez, Juan",
            "date": "2024-01-01",
            "doi": "10.1234/test.doi.1",
            "type": "Article",
            "issn": "1234-5678",
        },
        {
            "id": "item-2",
            "title": "Automated Metadata Ingestion",
            "author": "Gomez, Maria",
            "date": "2024-02-01",
            "doi": "10.1234/test.doi.2",
            "type": "Conference Paper",
            "issn": "1234-5678",
        },
    ])
    df.to_csv(csv_file, index=False)
    return str(csv_file)


@pytest.fixture
def valid_sedici_csv(tmp_path):
    """Genera un CSV SEDICI válido con dc.title y dc.identifier.uri."""
    csv_file = tmp_path / "valid_sedici.csv"
    df = pd.DataFrame([
        {
            "id": "10915/12345",
            "dc.title": "Previous Work on DSpace",
            "dc.identifier.uri": "http://sedici.unlp.edu.ar/handle/10915/12345",
            "dc.date.issued": "2023",
        }
    ])
    df.to_csv(csv_file, index=False)
    return str(csv_file)


class TestValidateInputCSVsNode:
    """Suite de pruebas unitarias para validate_input_csvs_node."""

    def test_valid_source_and_sedici_csvs_pass(self, valid_source_csv, valid_sedici_csv):
        """CSVs válidos de Source y SEDICI se validan exitosamente sin alteraciones."""
        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": valid_sedici_csv,
        }

        updates = validate_input_csvs_node(state)

        assert updates == {}

    def test_valid_source_without_sedici_csv_passes(self, valid_source_csv):
        """Si repository_csv_path no está presente o es None, solo se valida source y pasa."""
        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": "",
        }

        updates = validate_input_csvs_node(state)
        assert updates == {}

    def test_source_csv_missing_in_state_reports_error(self):
        """Si source_csv_path no está en el estado o está vacío, reporta un error fatal."""
        state: State = {}

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING", "source_csv_path", file="source")

    def test_source_csv_nonexistent_file_reports_error(self, tmp_path):
        """Si el archivo source_csv_path no existe físicamente, reporta un error fatal."""
        nonexistent = str(tmp_path / "does_not_exist.csv")
        state: State = {"source_csv_path": nonexistent}

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING", "no existe", file="source")

    def test_source_csv_empty_zero_bytes_reports_error(self, tmp_path):
        """Si source_csv_path tiene 0 bytes, reporta un error fatal."""
        empty_file = tmp_path / "empty_0bytes.csv"
        empty_file.write_text("")
        state: State = {"source_csv_path": str(empty_file)}

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_EMPTY", "vacío \\(0 bytes\\)", file="source")

    def test_source_csv_zero_rows_reports_error(self, tmp_path):
        """Si source_csv_path contiene cabecera pero 0 filas de datos, reporta un error fatal."""
        header_only = tmp_path / "header_only.csv"
        header_only.write_text("id,title,author\n")
        state: State = {"source_csv_path": str(header_only)}

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_EMPTY", "no contiene filas de datos", file="source")

    def test_source_without_title_and_without_doi_reports_error(self, tmp_path):
        """Si source_csv_path no tiene columna de título ni columna de DOI, reporta un error fatal temprano."""
        csv_file = tmp_path / "no_title_no_doi.csv"
        df = pd.DataFrame([
            {"id": "1", "author": "Smith, J.", "date": "2024", "type": "Article"}
        ])
        df.to_csv(csv_file, index=False)

        state: State = {"source_csv_path": str(csv_file)}

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING_COLUMNS", "no contiene columna de título ni de DOI", file="source")

    def test_source_without_title_but_with_doi_accepted(self, tmp_path):
        """Si no tiene columna título pero tiene DOI, se permite continuar para enriquecimiento."""
        csv_file = tmp_path / "no_title_has_doi.csv"
        df = pd.DataFrame([
            {"id": "1", "doi": "10.1000/182", "author": "Smith, J.", "date": "2024"}
        ])
        df.to_csv(csv_file, index=False)

        state: State = {"source_csv_path": str(csv_file)}

        updates = validate_input_csvs_node(state)
        assert "termination" not in updates

    def test_source_without_id_generates_autoincremental_id(self, tmp_path):
        """Si no hay columna identificadora candidata, genera 'id' autoincremental (1, 2, 3...)."""
        csv_file = tmp_path / "no_id.csv"
        df = pd.DataFrame([
            {"title": "Paper One", "author": "Author A", "date": "2024"},
            {"title": "Paper Two", "author": "Author B", "date": "2024"},
            {"title": "Paper Three", "author": "Author C", "date": "2024"},
        ])
        df.to_csv(csv_file, index=False)

        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir(parents=True, exist_ok=True)

        state: State = {
            "source_csv_path": str(csv_file),
            "workspace_dir": str(workspace_dir),
        }

        updates = validate_input_csvs_node(state)

        expected_new_path = str(workspace_dir / "source_with_id.csv")
        assert updates.get("source_csv_path") == expected_new_path
        assert state["source_csv_path"] == str(csv_file)  # el estado de entrada no se modifica
        assert os.path.isfile(expected_new_path)

        df_generated = pd.read_csv(expected_new_path)
        assert "id" in df_generated.columns
        # Verificar valores autoincrementales 1, 2, 3
        assert list(df_generated["id"]) == [1, 2, 3]
        assert list(df_generated["title"]) == ["Paper One", "Paper Two", "Paper Three"]

    def test_sedici_csv_nonexistent_reports_error(self, valid_source_csv, tmp_path):
        """Si repository_csv_path apunta a un archivo inexistente, reporta un error fatal."""
        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": str(tmp_path / "no_sedici.csv"),
        }

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING", "repository_csv_path no existe", file="repository")

    def test_sedici_csv_empty_zero_bytes_reports_error(self, valid_source_csv, tmp_path):
        """Si repository_csv_path está vacío (0 bytes), reporta un error fatal."""
        empty_repo = tmp_path / "empty_repo.csv"
        empty_repo.write_text("")

        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": str(empty_repo),
        }

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_EMPTY", "repository_csv_path está vacío", file="repository")

    def test_sedici_csv_missing_title_reports_error(self, valid_source_csv, tmp_path):
        """Si repository_csv_path no contiene dc.title ni title, reporta un error fatal."""
        bad_sedici = tmp_path / "sedici_no_title.csv"
        df = pd.DataFrame([
            {"id": "1", "dc.identifier.uri": "http://sedici/handle/1", "date": "2024"}
        ])
        df.to_csv(bad_sedici, index=False)

        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": str(bad_sedici),
        }

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING_COLUMNS", "columna de título SEDICI", file="repository")

    def test_sedici_csv_missing_identifier_reports_error(self, valid_source_csv, tmp_path):
        """Si repository_csv_path no contiene identificador SEDICI (dc.identifier.uri, etc.), reporta un error fatal."""
        bad_sedici = tmp_path / "sedici_no_id.csv"
        df = pd.DataFrame([
            {"id": "1", "dc.title": "Sample Title", "date": "2024"}
        ])
        df.to_csv(bad_sedici, index=False)

        state: State = {
            "source_csv_path": valid_source_csv,
            "repository_csv_path": str(bad_sedici),
        }

        updates = validate_input_csvs_node(state)

        _assert_reported(updates, "INPUT_CSV_MISSING_COLUMNS", "columna de identificador SEDICI", file="repository")

    def test_missing_habitual_columns_logs_warning(self, tmp_path, caplog):
        """Si faltan columnas habituales ('author', 'date', 'issn', 'type'), se emite logger.warning."""
        csv_file = tmp_path / "minimal.csv"
        df = pd.DataFrame([
            {"id": "1", "title": "Minimal Title"}
        ])
        df.to_csv(csv_file, index=False)

        state: State = {"source_csv_path": str(csv_file)}

        with caplog.at_level(logging.WARNING):
            validate_input_csvs_node(state)

        assert any("Columnas habituales ausentes" in record.message for record in caplog.records)

    def test_invalid_input_does_not_modify_state(self, tmp_path):
        """El error se devuelve en el update y no se escribe en el estado de entrada (efecto 3 de §1 en H4)."""
        state: State = {"source_csv_path": str(tmp_path / "no_existe.csv")}

        updates = validate_input_csvs_node(state)

        assert "termination" in updates
        assert state == {"source_csv_path": str(tmp_path / "no_existe.csv")}

    def test_source_with_doi_only_generates_synthetic_id(self, tmp_path):
        """Un CSV con columna 'doi' pero sin ID genera 'id' sintético y marca synthetic_id_column."""
        csv_file = tmp_path / "doi_source.csv"
        df = pd.DataFrame([
            {"title": "Paper 1", "doi": "10.1000/1", "author": "Author A"},
            {"title": "Paper 2", "doi": "", "author": "Author B"},
        ])
        df.to_csv(csv_file, index=False)

        state: State = {
            "source_csv_path": str(csv_file),
            "workspace_dir": str(tmp_path),
        }

        updates = validate_input_csvs_node(state)
        assert updates.get("synthetic_id_column") == "id"
        assert "synthetic_id_column" not in state

        df_res = pd.read_csv(updates["source_csv_path"])
        assert "id" in df_res.columns
        assert list(df_res["id"]) == [1, 2]
        assert "doi" in df_res.columns

    def test_source_with_nulls_in_existing_id_generates_synthetic_id_column(self, tmp_path):
        """Si la columna 'id' preexistente tiene nulos, genera 'synthetic_id' sin pisar la original."""
        csv_file = tmp_path / "dirty_id.csv"
        df = pd.DataFrame([
            {"id": "doc-1", "title": "Paper 1", "author": "Author A"},
            {"id": "", "title": "Paper 2", "author": "Author B"},
        ])
        df.to_csv(csv_file, index=False)

        state: State = {
            "source_csv_path": str(csv_file),
            "workspace_dir": str(tmp_path),
        }

        updates = validate_input_csvs_node(state)
        assert updates.get("synthetic_id_column") == "synthetic_id"

        df_res = pd.read_csv(updates["source_csv_path"])
        assert "synthetic_id" in df_res.columns
        assert "id" in df_res.columns
        assert list(df_res["synthetic_id"]) == [1, 2]

    def test_source_with_duplicate_candidate_id_generates_synthetic_id(self, tmp_path):
        """Si una columna candidata como 'url' tiene duplicados, no se acepta y se crea columna sintética."""
        csv_file = tmp_path / "duplicate_url.csv"
        df = pd.DataFrame([
            {"title": "Part 1", "url": "https://repo.org/issue/1", "author": "Author A"},
            {"title": "Part 2", "url": "https://repo.org/issue/1", "author": "Author B"},
        ])
        df.to_csv(csv_file, index=False)

        state: State = {
            "source_csv_path": str(csv_file),
            "workspace_dir": str(tmp_path),
        }

        updates = validate_input_csvs_node(state)
        assert updates.get("synthetic_id_column") == "id"

        df_res = pd.read_csv(updates["source_csv_path"])
        assert "id" in df_res.columns
        assert "url" in df_res.columns
        assert list(df_res["id"]) == [1, 2]

    def test_source_with_clean_candidate_id_does_not_generate_synthetic_id(self, tmp_path):
        """Si una columna candidata como 'handle' es 100% única y sin nulos, se acepta y no se inyecta synthetic_id."""
        csv_file = tmp_path / "clean_handle.csv"
        df = pd.DataFrame([
            {"title": "Paper 1", "handle": "hdl:100/1", "author": "Author A"},
            {"title": "Paper 2", "handle": "hdl:100/2", "author": "Author B"},
        ])
        df.to_csv(csv_file, index=False)

        state: State = {
            "source_csv_path": str(csv_file),
            "workspace_dir": str(tmp_path),
        }

        updates = validate_input_csvs_node(state)
        assert "synthetic_id_column" not in updates
