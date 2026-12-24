"""
Tests unitarios para el nodo Deduplicate (packages/bulk_import/nodes/dedup_node.py).
"""

import os
from unittest.mock import ANY, AsyncMock, MagicMock, patch
import pytest
import httpx

from packages.bulk_import.nodes.dedup_node import deduplicate, _log_csv_columns


class TestDeduplicateNode:
    """Verifica la invocación aislada del cliente de deduplicación y el guardado de resultados."""

    @pytest.mark.asyncio
    async def test_deduplicate_success(self, tmp_path):
        sedici_csv = tmp_path / "generic_sedici.csv"
        sedici_csv.write_text("id,title,author\nsedici_1,Articulo SEDICI,Perez")
        source_csv = tmp_path / "generic_source.csv"
        source_csv.write_text("id,title,author\nsource_1,Articulo Fuente,Perez")
        dedup_output = tmp_path / "dedup.csv"

        state = {
            "source_name": "mi_fuente",
            "generic_sedici_csv_path": str(sedici_csv),
            "generic_source_csv_path": str(source_csv),
            "dedup_output_csv_path": str(dedup_output),
        }

        expected_bytes = (
            b"id_document1,id_document2,similarity\n"
            b"source_1,sedici_1,95.0\n"
        )

        with patch("packages.bulk_import.nodes.dedup_node.deduplicator_client", return_value=AsyncMock()) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.detect_duplicates.return_value = expected_bytes
            mock_client_cls.return_value = mock_client

            result = await deduplicate(state)

            assert result["node_errors"] == {"Deduplicate": None}  # clear_error
            mock_client.detect_duplicates.assert_called_once_with(
                csv_file1_path=str(sedici_csv),
                csv_file2_path=str(source_csv),
                source_name="mi_fuente",
                on_progress=ANY,
                job_store=ANY,
            )
            job_store = mock_client.detect_duplicates.call_args.kwargs["job_store"]
            assert job_store.path == f"{dedup_output}.job.json"
            assert os.path.isfile(dedup_output)
            with open(dedup_output, "rb") as fh:
                assert fh.read() == expected_bytes

    @pytest.mark.asyncio
    async def test_deduplicate_sends_the_sanitizer_copies(self, tmp_path):
        """Si el PreDedupSanitizer dejó copias para el Deduplicador, se envían esas y no los genéricos."""
        paths = {}
        for name in ("generic_sedici", "generic_source", "dedup_sedici", "dedup_source"):
            paths[name] = tmp_path / f"{name}.csv"
            paths[name].write_text("id,title,author,date,type\n1,t,a,2020,x\n")
        state = {
            "source_name": "mi_fuente",
            "generic_sedici_csv_path": str(paths["generic_sedici"]),
            "generic_source_csv_path": str(paths["generic_source"]),
            "dedup_sedici_csv_path": str(paths["dedup_sedici"]),
            "dedup_source_csv_path": str(paths["dedup_source"]),
            "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
        }
        with patch("packages.bulk_import.nodes.dedup_node.deduplicator_client") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.detect_duplicates.return_value = b"id_document1,id_document2,similarity\n"
            mock_client_cls.return_value = mock_client
            await deduplicate(state)

        kwargs = mock_client.detect_duplicates.call_args.kwargs
        assert (kwargs["csv_file1_path"], kwargs["csv_file2_path"]) == (
            str(paths["dedup_sedici"]), str(paths["dedup_source"]),
        )

    def test_log_csv_columns_handles_unreadable_file(self, tmp_path):
        """No debe lanzar excepción si un CSV no se puede leer para loguear columnas."""
        non_existent = str(tmp_path / "no_existe.csv")
        # Debe capturar y advertir en logger sin crashear
        _log_csv_columns(non_existent, "TEST")

    @pytest.mark.asyncio
    async def test_deduplicate_client_error_propagates(self, tmp_path):
        """
        Desde F5 el nodo no captura la excepción del servicio: la reintenta la
        RetryPolicy y la clasifica el error_handler (ver tests/unit/errors).
        """
        sedici_csv = tmp_path / "generic_sedici.csv"
        sedici_csv.write_text("id,title\n1,A")
        source_csv = tmp_path / "generic_source.csv"
        source_csv.write_text("id,title\n2,B")

        state = {
            "source_name": "test",
            "generic_sedici_csv_path": str(sedici_csv),
            "generic_source_csv_path": str(source_csv),
            "dedup_output_csv_path": str(tmp_path / "out.csv"),
        }

        with patch("packages.bulk_import.nodes.dedup_node.deduplicator_client", return_value=AsyncMock()) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.detect_duplicates.side_effect = httpx.ConnectError("Deduplicator backend down")
            mock_client_cls.return_value = mock_client

            with pytest.raises(httpx.ConnectError, match="Deduplicator backend down"):
                await deduplicate(state)

    @pytest.mark.asyncio
    async def test_deduplicate_unknown_exception_propagates(self, tmp_path):
        """D7 de H4: lo que el clasificador no reconoce no se convierte en error del nodo."""
        state = {
            "generic_sedici_csv_path": str(tmp_path / "a.csv"),
            "generic_source_csv_path": str(tmp_path / "b.csv"),
            "dedup_output_csv_path": str(tmp_path / "out.csv"),
        }
        with patch("packages.bulk_import.nodes.dedup_node.deduplicator_client", return_value=AsyncMock()) as mock_client_cls:
            mock_client_cls.return_value.detect_duplicates.side_effect = KeyError("columna")
            with pytest.raises(KeyError):
                await deduplicate(state)

    @pytest.mark.asyncio
    async def test_deduplicate_output_write_failure_is_reported(self, tmp_path):
        """Antes de H4, `_save_csv` devolvía {"error": ...} y el error se perdía."""
        state = {
            "generic_sedici_csv_path": str(tmp_path / "a.csv"),
            "generic_source_csv_path": str(tmp_path / "b.csv"),
            "dedup_output_csv_path": str(tmp_path / "out.csv"),
        }
        with patch("packages.bulk_import.nodes.dedup_node.deduplicator_client", return_value=AsyncMock()) as mock_client_cls, \
             patch("packages.bulk_import.nodes.dedup_node._save_csv", side_effect=OSError("disco lleno")):
            mock_client_cls.return_value.detect_duplicates.return_value = b"id\n"
            result = await deduplicate(state)
        assert result["termination"]["code"] == "DEDUP_OUTPUT_WRITE_FAILED"
