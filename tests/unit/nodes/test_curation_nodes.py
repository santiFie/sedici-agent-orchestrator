"""
Tests unitarios para el nodo de Curación de Metadatos (packages/bulk_import/nodes/curation_nodes.py).
"""

import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pandas as pd
import pytest
from langchain_core.exceptions import OutputParserException

from packages.bulk_import.nodes.curation_nodes import (
    CsvHandler,
    CurationStats,
    curate_metadata_node,
)
from packages.bulk_import.utils.llm_errors import LLMNotConfiguredError


class TestCsvHandler:
    """Verifica el lector y escritor de CSVs canónicos de curación."""

    def test_read_and_write(self, tmp_path):
        csv_file = str(tmp_path / "test.csv")
        records = [
            {"id": "doc1", "title": "Titulo 1", "author": "Autor 1", "extra_col": "val1"},
            {"id": "doc2", "title": "Titulo 2", "author": "Autor 2", "_internal_key": "ignore"},
        ]

        CsvHandler.write(records, csv_file)
        assert os.path.isfile(csv_file)

        read_records = CsvHandler.read(csv_file)
        assert len(read_records) == 2
        assert read_records[0]["id"] == "doc1"
        assert read_records[0]["extra_col"] == "val1"
        assert "_internal_key" not in read_records[1]


class TestCurateMetadataNode:
    """Verifica el nodo curate_metadata_node de forma aislada."""

    @pytest.mark.asyncio
    async def test_missing_source_csv_raises_value_error(self, tmp_path):
        state = {"workspace_dir": str(tmp_path)}
        with pytest.raises(ValueError, match="'source_csv_path' no está definido"):
            await curate_metadata_node(state)

    @pytest.mark.asyncio
    async def test_non_existent_csv_reports_fatal_error(self, tmp_path):
        """Un CSV inexistente es `SOURCE_CSV_MISSING` (fatal), ya no un `curation_stats["error"]` perdido."""
        missing = str(tmp_path / "inexistente.csv")
        state = {
            "source_csv_path": missing,
            "workspace_dir": str(tmp_path),
        }
        res = await curate_metadata_node(state)
        assert res["termination"]["code"] == "SOURCE_CSV_MISSING"
        assert res["termination"]["cause"].context == {"path": missing}

    @pytest.mark.asyncio
    async def test_empty_csv_writes_empty_output(self, tmp_path):
        empty_csv = tmp_path / "empty.csv"
        empty_csv.write_text("id,title,author\n")

        state = {
            "source_csv_path": str(empty_csv),
            "workspace_dir": str(tmp_path),
        }
        res = await curate_metadata_node(state)
        assert os.path.isfile(res["curated_csv_path"])
        assert "pending_to_review_csv_path" not in res
        assert res["curation_stats"]["total"] == 0

    @pytest.mark.asyncio
    async def test_clean_batch_zero_tokens_never_calls_agent(self, tmp_path):
        """Si los registros son limpios (Capa 1), el agente LLM nunca se invoca."""
        source_csv = tmp_path / "clean_source.csv"
        records = [
            {
                "id": "item_01",
                "title": "A Systematic Review of Clean Architecture",
                "author": "Martin, Robert C.",
                "description": "An exhaustive analysis.",
                "date": "2024",
                "type": "Article",
                "subject": "Software Engineering",
                "issn": "1234-5678",
                "isbn": "",
                "doi": "10.1000/182",
                "citation": "Journal of Software",
                "rights": "Open Access",
                "rightsurl": "http://example.com/license",
            }
        ]
        CsvHandler.write(records, str(source_csv))

        state = {
            "source_csv_path": str(source_csv),
            "workspace_dir": str(tmp_path),
        }

        with patch("packages.bulk_import.nodes.curation_nodes.build_metadata_curator_agent") as mock_build_agent:
            res = await curate_metadata_node(state)

            mock_build_agent.assert_not_called()
            assert res["curation_stats"]["limpias"] == 1
            assert res["curation_stats"]["sospechosas_detectadas"] == 0
            assert "pending_to_review_csv_path" not in res
            assert os.path.isfile(res["curated_csv_path"])

    @pytest.mark.asyncio
    async def test_unresolvable_items_sent_to_pending_quarantine(self, tmp_path):
        """Registros sin datos o con anomalías graves no subsanadas van a cuarentena."""
        source_csv = tmp_path / "quarantine_source.csv"
        # Fila sin ningún dato bibliográfico útil -> clasificada como sin_datos
        records = [
            {
                "id": "empty_item",
                "title": "",
                "author": "",
                "description": "",
                "date": "",
                "type": "",
                "subject": "",
                "issn": "",
                "isbn": "",
                "doi": "",
                "citation": "",
                "rights": "",
                "rightsurl": "",
            }
        ]
        CsvHandler.write(records, str(source_csv))

        state = {
            "source_csv_path": str(source_csv),
            "workspace_dir": str(tmp_path),
        }

        res = await curate_metadata_node(state)

        assert res["curation_stats"]["sin_datos"] == 1
        assert res["pending_to_review_csv_path"] is not None
        assert os.path.isfile(res["pending_to_review_csv_path"])

        df_pending = pd.read_csv(res["pending_to_review_csv_path"])
        assert len(df_pending) == 1
        assert df_pending.iloc[0]["id"] == "empty_item"

    @pytest.mark.asyncio
    async def test_pending_quarantine_respects_path_from_state(self, tmp_path):
        """Si el estado define pending_to_review_csv_path, la cuarentena se escribe ahí y no en el workspace."""
        source_csv = tmp_path / "quarantine_source.csv"
        CsvHandler.write([{"id": "empty_item", "title": "", "author": ""}], str(source_csv))
        work_dir = tmp_path / "work"
        artifacts_dir = tmp_path / "artifacts"
        work_dir.mkdir()
        artifacts_dir.mkdir()
        configured_pending = artifacts_dir / "pending_to_review.csv"

        state = {
            "source_csv_path": str(source_csv),
            "workspace_dir": str(work_dir),
            "pending_to_review_csv_path": str(configured_pending),
        }

        res = await curate_metadata_node(state)

        assert res["pending_to_review_csv_path"] == str(configured_pending)
        assert configured_pending.is_file()
        assert not (work_dir / "pending_to_review.csv").exists()

class TestAgentFailures:
    """D21 de H6: un registro que falla va a revisión; sin LLM disponible falla el nodo."""

    @staticmethod
    def _state(tmp_path, rows: int = 3) -> dict:
        source_csv = tmp_path / "source.csv"
        CsvHandler.write([
            # CAMPO_VACIO en `author`: los correctores no inventan datos, así que va al agente
            {"id": f"item_{i}.pdf", "title": f"Un título completo y legible {i}", "author": "", "date": "2020",
             "type": "Articulo", "description": "Texto normal."}
            for i in range(rows)
        ], str(source_csv))
        return {"source_csv_path": str(source_csv), "workspace_dir": str(tmp_path)}

    @staticmethod
    def _agent(answer):
        async def ainvoke(value, config=None):
            row_id = re.search(r'"id": "([^"]+)"', value["messages"][0].content).group(1)
            return answer(row_id)
        return patch(
            "packages.bulk_import.nodes.curation_nodes.build_metadata_curator_agent",
            AsyncMock(return_value=SimpleNamespace(ainvoke=ainvoke)),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        OutputParserException("formato inválido"),
        openai.BadRequestError("registro demasiado largo", response=httpx.Response(400, request=httpx.Request("POST", "http://llm")), body=None),
    ], ids=["formato", "pedido_rechazado"])
    async def test_one_failed_row_goes_to_review_with_the_detail(self, tmp_path, error):
        def answer(row_id):
            if row_id == "item_1.pdf":
                raise error
            return {"corrections": [{"id": row_id, "author": "Pérez, Juan", "correction_notes": "ok"}]}

        with self._agent(answer):
            result = await curate_metadata_node(self._state(tmp_path))

        assert list(pd.read_csv(result["curated_csv_path"])["id"]) == ["item_0.pdf", "item_2.pdf"]
        pending = pd.read_csv(result["pending_to_review_csv_path"])
        assert list(pending["id"]) == ["item_1.pdf"]
        assert str(error) in pending["correction_notes"][0]
        assert result["curation_stats"]["errores"] == 1

    @pytest.mark.asyncio
    async def test_exhausted_llm_fails_the_node(self, tmp_path):
        """Antes todo el lote quedaba marcado para revisión manual, como si los datos estuvieran mal."""
        def answer(row_id):
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://llm"))

        with self._agent(answer), pytest.raises(openai.APIConnectionError):
            await curate_metadata_node(self._state(tmp_path))

    @pytest.mark.asyncio
    async def test_agent_that_cannot_be_built_fails_the_node(self, tmp_path):
        with patch(
            "packages.bulk_import.nodes.curation_nodes.build_metadata_curator_agent", AsyncMock(side_effect=LLMNotConfiguredError("x")),
        ), pytest.raises(LLMNotConfiguredError):
            await curate_metadata_node(self._state(tmp_path))
