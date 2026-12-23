"""
Tests unitarios para los nodos de Crosswalk (packages/bulk_import/nodes/crosswalk_nodes.py y subgrafos).
"""

import csv
import json
import os
import shutil
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from packages.bulk_import.clients.crosswalk_client import CrosswalkApiError
from packages.bulk_import.nodes.crosswalk_nodes import (
    CrosswalkRunner,
    _run_crosswalk,
    _save_csv,
    map_source_to_generic,
    prepare_separated_source,
    map_sedici_to_generic,
    map_to_sedici_format,
)
from packages.bulk_import.subgraphs.crosswalk_dedup import bypass_source_crosswalk
from packages.bulk_import.nodes.source_to_generic.node import (
    generate_source_crosswalk_config,
    SourceToGenericCrosswalkGenerator,
)


class TestCrosswalkRunner:
    """Verifica el servicio CrosswalkRunner que invoca la API del microservicio."""

    @pytest.mark.asyncio
    async def test_run_success(self, tmp_path):
        in_csv = str(tmp_path / "in.csv")
        cfg_json = str(tmp_path / "cfg.json")
        out_csv = str(tmp_path / "out.csv")

        with open(in_csv, "w") as f:
            f.write("a,b\n1,2\n")
        with open(cfg_json, "w") as f:
            f.write("[]")

        expected_bytes = b"id,title\n1,Test"

        with patch("packages.bulk_import.nodes.crosswalk_nodes.CrosswalkClient", return_value=AsyncMock()) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.run_crosswalk.return_value = expected_bytes
            mock_client_cls.return_value = mock_client

            runner = CrosswalkRunner()
            msg = await runner.run(in_csv, cfg_json, out_csv)

            assert "Éxito" in msg
            assert os.path.isfile(out_csv)
            with open(out_csv, "rb") as fh:
                assert fh.read() == expected_bytes

    def test_run_creates_parent_directories(self, tmp_path):
        nested_out = str(tmp_path / "nested" / "subfolder" / "out.csv")
        runner = CrosswalkRunner()
        runner._write_output(b"dummy,content\n", nested_out)

        assert os.path.isfile(nested_out)

    @pytest.mark.asyncio
    async def test_run_propagates_api_error_unwrapped(self, tmp_path):
        """D7 de H4: la excepción del cliente se propaga tal cual, para que la clasifique el error_handler."""
        with patch("packages.bulk_import.nodes.crosswalk_nodes.CrosswalkClient", return_value=AsyncMock()) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.run_crosswalk.side_effect = CrosswalkApiError("Job 42 failed", job_id=42)
            mock_client_cls.return_value = mock_client

            runner = CrosswalkRunner()
            with pytest.raises(CrosswalkApiError, match="Job 42 failed") as info:
                await runner.run("in.csv", "cfg.json", "out.csv")
            assert info.value.job_id == 42


class TestCrosswalkNodes:
    """Verifica las funciones de nodo de LangGraph para crosswalk."""

    @pytest.mark.asyncio
    async def test_map_source_to_generic(self, tmp_path):
        state = {
            "source_csv_path": str(tmp_path / "src.csv"),
            "source_crosswalk_config": str(tmp_path / "src_cfg.json"),
            "generic_source_csv_path": str(tmp_path / "gen_src.csv"),
        }
        # Sin separador multivaluado: el CSV y el config se envían tal cual
        (tmp_path / "src_cfg.json").write_text(
            json.dumps([[{"left": "title", "replace": "title"}], {"original_separator": "||"}]), encoding="utf-8",
        )

        with patch("packages.bulk_import.nodes.crosswalk_nodes._runner.run") as mock_run:
            mock_run.return_value = "OK"
            res = await map_source_to_generic(state)

            assert res == {}
            mock_run.assert_called_once_with(
                csv_input_path=state["source_csv_path"],
                config_json_path=state["source_crosswalk_config"],
                csv_output_path=state["generic_source_csv_path"],
            )

    @pytest.mark.parametrize(("settings", "author", "expected"), [
        ({"original_separator": "||", "separator_regex": r"(?<=[a-z])(?=[A-Z])"}, "G. AadE. Abbott", "G. Aad|E. Abbott"),
        ({"original_separator": ";"}, "Pérez, J;Gómez, A", "Pérez, J|Gómez, A"),
    ])
    def test_only_authors_and_subjects_are_separated(self, tmp_path, settings, author, expected):
        """El motor aplicaba el separador a todas las columnas y el Deduplicador recibía títulos partidos."""
        title = "Diphotons at 75 GeV; a search"
        source, config = tmp_path / "src.csv", tmp_path / "cfg.json"
        with open(source, "w", encoding="utf-8-sig", newline="") as fh:
            csv.writer(fh, delimiter="\t").writerows([["Title", "Authors", "Topics"], [title, author, author]])
        mappings = [{"left": "Title", "replace": "title"}, {"left": "Auth*", "replace": "author"},
                    {"left": "Topics", "replace": "subject"}]
        options = {"replace_separator": "|", "file_delimiter": "\t", **settings}
        config.write_text(json.dumps([mappings, options]), encoding="utf-8")

        out_csv, out_config = prepare_separated_source(str(source), str(config), str(tmp_path / "ws"))

        with open(out_csv, encoding="utf-8", newline="") as fh:
            assert list(csv.reader(fh, delimiter="\t"))[1] == [title, expected, expected]
        sent = json.loads(open(out_config, encoding="utf-8").read())
        assert sent == [mappings, {"replace_separator": "|", "file_delimiter": "\t", "original_separator": "||"}]
        # El config guardado conserva el separador: lo usan la reconciliación y la caché
        assert json.loads(config.read_text(encoding="utf-8"))[1] == options

    def test_without_a_separator_the_original_files_are_sent(self, tmp_path):
        config = tmp_path / "cfg.json"
        config.write_text(json.dumps([[], {"original_separator": "||", "replace_separator": "|"}]), encoding="utf-8")
        assert prepare_separated_source("/src.csv", str(config), str(tmp_path)) == ("/src.csv", str(config))

    @pytest.mark.asyncio
    async def test_map_sedici_to_generic(self, tmp_path):
        state = {
            "repository_csv_path": str(tmp_path / "repo.csv"),
            "sedici_crosswalk_config": str(tmp_path / "sedici_cfg.json"),
            "generic_sedici_csv_path": str(tmp_path / "gen_sedici.csv"),
        }

        with patch("packages.bulk_import.nodes.crosswalk_nodes._runner.run") as mock_run:
            mock_run.return_value = "OK"
            res = await map_sedici_to_generic(state)

            assert res == {}
            mock_run.assert_called_once_with(
                csv_input_path=state["repository_csv_path"],
                config_json_path=state["sedici_crosswalk_config"],
                csv_output_path=state["generic_sedici_csv_path"],
            )

    @pytest.mark.asyncio
    async def test_map_to_sedici_format(self, tmp_path):
        state = {
            "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
            "sedici_target_crosswalk_config": str(tmp_path / "target_cfg.json"),
            "sedici_ready_csv_path": str(tmp_path / "sedici_ready.csv"),
        }

        with patch("packages.bulk_import.nodes.crosswalk_nodes._runner.run") as mock_run:
            mock_run.return_value = "OK"
            res = await map_to_sedici_format(state)

            assert res == {}
            mock_run.assert_called_once_with(
                csv_input_path=state["reconciled_csv_path"],
                config_json_path=state["sedici_target_crosswalk_config"],
                csv_output_path=state["sedici_ready_csv_path"],
            )

    @pytest.mark.asyncio
    async def test_bypass_source_crosswalk(self, tmp_path):
        curated_csv = tmp_path / "curated.csv"
        curated_csv.write_text("id,title\n1,Curado")
        target_csv = tmp_path / "generic_source.csv"

        state = {
            "curated_csv_path": str(curated_csv),
            "generic_source_csv_path": str(target_csv),
        }

        res = await bypass_source_crosswalk(state)
        assert res == {}
        assert os.path.isfile(target_csv)
        assert target_csv.read_text() == "id,title\n1,Curado"

    @pytest.mark.asyncio
    async def test_generate_source_crosswalk_config_existing_cache(self, tmp_path):
        cfg_file = tmp_path / "crosswalk_config_springer.json"
        cfg_file.write_text("[]")
        src_csv = tmp_path / "source.csv"
        src_csv.write_text("Title,Authors\nArticulo,Juan")

        state = {
            "source_name": "springer",
            "source_csv_path": str(src_csv),
            "workspace_dir": str(tmp_path),
        }

        with patch.object(
            SourceToGenericCrosswalkGenerator,
            "get_existing_config",
            return_value={"source_crosswalk_config": str(cfg_file)},
        ):
            res = await generate_source_crosswalk_config(state)
            assert res["source_crosswalk_config"] == str(cfg_file)
