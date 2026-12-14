"""
Tests unitarios para los nodos del subgrafo de Ingesta (core/nodes/ingest_nodes.py).
"""

import os
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pandas as pd
import pytest
from minio.error import S3Error
from urllib3.exceptions import ProtocolError

from core.nodes.ingest_nodes import pdf_ingest_node, route_input_source
from core.subgraphs.ingest import build_ingest_subgraph


class TestRouteInputSource:
    """Verifica la función de enrutamiento condicional."""

    def test_route_input_source_defaults_to_csv(self):
        assert route_input_source({}) == "csv"
        assert route_input_source({"input_source_type": "csv"}) == "csv"

    def test_route_input_source_pdf_minio(self):
        assert route_input_source({"input_source_type": "pdf_minio"}) == "pdf_minio"


class TestPdfIngestNode:
    """Verifica el nodo pdf_ingest_node de forma aislada."""

    @pytest.mark.asyncio
    async def test_missing_bucket_raises_value_error(self, tmp_path):
        """Si minio_bucket no está en el state, debe lanzar ValueError."""
        state = {"workspace_dir": str(tmp_path)}
        with pytest.raises(ValueError, match="'minio_bucket' no está definido"):
            await pdf_ingest_node(state)

    @pytest.mark.asyncio
    async def test_bucket_not_found_reports_fatal_error(self, tmp_path):
        """Si el bucket no existe en MinIO, se loguea y se reporta `MINIO_BUCKET_NOT_FOUND` (fatal)."""
        state = {
            "workspace_dir": str(tmp_path),
            "minio_bucket": "bucket_fantasma",
        }

        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("core.nodes.ingest_nodes.logger.error") as mock_log_error:

            mock_minio_instance = MagicMock()
            mock_minio_instance.bucket_exists.return_value = False
            mock_minio_cls.return_value = mock_minio_instance

            result = await pdf_ingest_node(state)

            mock_minio_instance.bucket_exists.assert_called_once_with("bucket_fantasma")
            mock_log_error.assert_called()
            assert "bucket_fantasma" in mock_log_error.call_args[0][1]

        termination = result["termination"]
        assert (termination["kind"], termination["code"], termination["node"]) == (
            "fatal", "MINIO_BUCKET_NOT_FOUND", "PDFIngest",
        )
        assert termination["cause"].context == {"bucket": "bucket_fantasma"}

    @pytest.mark.asyncio
    async def test_pdf_ingest_success_writes_csv(self, tmp_path):
        """Flujo exitoso: extrae metadatos de los PDFs y genera el CSV."""
        state = {
            "workspace_dir": str(tmp_path),
            "minio_bucket": "importacion",
            "minio_prefix": "lote1/",
        }

        mock_obj1 = MagicMock(object_name="lote1/articulo1.pdf")
        mock_obj2 = MagicMock(object_name="lote1/articulo2.pdf")

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"%PDF-1.4 fake content"

        metadata_payload = {
            "data": {
                "title": "Titulo Simulado",
                "creator": ["Perez, Juan"],
                "director": [],
                "abstract": "Resumen del trabajo",
                "date": "2024",
                "type": "Articulo",
                "subject": "Ciencias",
                "issn": "1234-5678",
                "isbn": "",
                "doi": "10.1000/182",
                "originPlaceInfo": "La Plata",
                "rights": "Creative Commons",
                "rightsurl": "http://cc.org",
            }
        }

        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("core.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock) as mock_extract:

            mock_minio = MagicMock()
            mock_minio.bucket_exists.return_value = True
            mock_minio.list_objects.return_value = [mock_obj1, mock_obj2]
            mock_minio.get_object.return_value = mock_resp
            mock_minio_cls.return_value = mock_minio

            mock_extract.return_value = metadata_payload["data"]

            result = await pdf_ingest_node(state)

            expected_csv = os.path.join(str(tmp_path), "source_from_pdfs.csv")
            assert result["source_csv_path"] == expected_csv
            assert os.path.isfile(expected_csv)

            df = pd.read_csv(expected_csv)
            assert len(df) == 2
            assert df.iloc[0]["title"] == "Titulo Simulado"
            assert df.iloc[0]["author"] == "Perez, Juan"
            assert df.iloc[0]["doi"] == "10.1000/182"

    @pytest.mark.asyncio
    async def test_empty_bucket_writes_empty_csv(self, tmp_path):
        """Si no hay archivos PDF en el bucket, genera un CSV vacío sin fallar."""
        state = {
            "workspace_dir": str(tmp_path),
            "minio_bucket": "importacion",
        }

        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls:
            mock_minio = MagicMock()
            mock_minio.bucket_exists.return_value = True
            mock_minio.list_objects.return_value = []
            mock_minio_cls.return_value = mock_minio

            result = await pdf_ingest_node(state)

            expected_csv = os.path.join(str(tmp_path), "source_from_pdfs.csv")
            assert result["source_csv_path"] == expected_csv
            assert os.path.isfile(expected_csv)

            df = pd.read_csv(expected_csv)
            assert len(df) == 0
            assert "title" in df.columns

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["bucket_exists", "list_objects"])
    async def test_minio_failure_leaves_the_node(self, tmp_path, method):
        """D13 de H6: el nodo no captura los errores de MinIO, para que corran su RetryPolicy y su clasificador."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}

        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls:
            mock_minio_cls.return_value.bucket_exists.return_value = True
            getattr(mock_minio_cls.return_value, method).side_effect = ProtocolError("Connection reset")
            with pytest.raises(ProtocolError):
                await pdf_ingest_node(state)

    @pytest.mark.asyncio
    async def test_invalid_bucket_name_is_a_missing_bucket(self, tmp_path):
        """El SDK lanza ValueError con un nombre inválido: se informa como bucket inexistente, sin consultar a MinIO."""
        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls:
            result = await pdf_ingest_node({"workspace_dir": str(tmp_path), "minio_bucket": "Nombre Inválido"})

        assert result["termination"]["code"] == "MINIO_BUCKET_NOT_FOUND"
        mock_minio_cls.return_value.bucket_exists.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("s3_code", "code"), [
        ("InvalidBucketName", "MINIO_BUCKET_NOT_FOUND"), ("AccessDenied", "MINIO_AUTH_REJECTED"),
    ])
    @pytest.mark.parametrize("method", ["bucket_exists", "list_objects"])
    async def test_s3_errors_are_classified_in_the_real_graph(self, tmp_path, method, s3_code, code):
        """
        El SDK congela `S3Error` y LangGraph no podía anotarlo: el `error_handler` recibía un
        `AttributeError` y la ejecución se rompía. Solo se ve con el nodo dentro de un grafo.
        """
        error = S3Error(response=None, code=s3_code, message="m", resource="/JAIO", request_id="1", host_id="h")
        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls:
            getattr(mock_minio_cls.return_value, method).side_effect = error
            graph = await build_ingest_subgraph()
            state = await graph.ainvoke({
                "workspace_dir": str(tmp_path), "input_source_type": "pdf_minio", "minio_bucket": "JAIO", "minio_prefix": "",
            })
        assert state["termination"]["code"] == code

    def test_minio_client_uses_bounded_timeouts_and_configured_endpoint(self):
        """H5/H9: el endpoint sale de `config` y el cliente no hereda los 300 s del SDK."""
        from core.nodes.ingest_nodes import _build_minio_client

        with patch("core.nodes.ingest_nodes.config") as cfg:
            cfg.MINIO_ENDPOINT = "minio.test:9000"
            cfg.MINIO_SECURE = False
            cfg.MINIO_ROOT_USER, cfg.MINIO_ROOT_PASSWORD = "u", "p"
            cfg.MINIO_CONNECT_TIMEOUT, cfg.MINIO_READ_TIMEOUT, cfg.MINIO_MAX_RETRIES = 5.0, 60.0, 2
            client = _build_minio_client()

        pool = client._http
        assert client._base_url.host == "minio.test:9000"
        assert (pool.connection_pool_kw["timeout"].connect_timeout, pool.connection_pool_kw["timeout"].read_timeout) == (5.0, 60.0)
        assert pool.connection_pool_kw["retries"].total == 2

    @staticmethod
    def _minio_with(objects: list[str]) -> MagicMock:
        mock_minio = MagicMock()
        mock_minio.bucket_exists.return_value = True
        mock_minio.list_objects.return_value = [MagicMock(object_name=name) for name in objects]
        mock_minio.get_object.return_value = MagicMock(read=MagicMock(return_value=b"%PDF"))
        return mock_minio

    @pytest.mark.asyncio
    async def test_failed_pdfs_go_to_quarantine(self, tmp_path):
        """D16: un PDF que falla va a la cuarentena y no es un error del nodo."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        async def extract(_http, filename, _bytes):
            if filename == "b.pdf":
                raise RuntimeError("PDF corrupto")
            return {"title": "Ok"}

        with patch("core.nodes.ingest_nodes.Minio", return_value=self._minio_with(["a.pdf", "b.pdf"])), \
             patch("core.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            result = await pdf_ingest_node(state)

        assert "node_errors" not in result and "termination" not in result
        quarantine = pd.read_csv(result["pdf_quarantine_path"])
        assert list(quarantine["object"]) == ["b.pdf"]
        assert "PDF corrupto" in quarantine.iloc[0]["error"]
        assert len(pd.read_csv(result["source_csv_path"])) == 1

    @pytest.mark.asyncio
    async def test_all_pdfs_failed_reports_fatal(self, tmp_path):
        """Si fallan todos los PDFs, el nodo reporta `PDF_ALL_FAILED` con una muestra acotada."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        names = [f"f{i}.pdf" for i in range(7)]

        with patch("core.nodes.ingest_nodes.Minio", return_value=self._minio_with(names)), \
             patch("core.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock, side_effect=RuntimeError("caído")):
            result = await pdf_ingest_node(state)

        termination = result["termination"]
        assert termination["code"] == "PDF_ALL_FAILED"
        context = termination["cause"].context
        assert (context["total"], context["failed"]) == (7, 7)
        assert len(context["sample"]) == 5
        assert os.path.isfile(context["quarantine_path"])

    @pytest.mark.asyncio
    async def test_pdf_ingest_separates_creator_and_director(self, tmp_path):
        """Verifica que director y creator no se mezclen en author y se guarden separados."""
        state = {
            "workspace_dir": str(tmp_path),
            "minio_bucket": "importacion",
            "minio_prefix": "tesis/",
        }

        mock_obj = MagicMock(object_name="tesis/tesis1.pdf")
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"%PDF fake"

        metadata_payload = {
            "data": {
                "title": "Tesis sobre IA",
                "creator": ["Alumno, Juan"],
                "director": ["Profesor, Carlos", "Dra, Maria"],
                "abstract": "Resumen tesis",
                "date": "2024",
                "type": "Tesis",
                "subject": "Informatica",
                "issn": "",
                "isbn": "",
                "doi": "",
                "originPlaceInfo": "UNLP",
                "rights": "",
                "rightsurl": "",
            }
        }

        with patch("core.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("core.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock) as mock_extract:

            mock_minio = MagicMock()
            mock_minio.bucket_exists.return_value = True
            mock_minio.list_objects.return_value = [mock_obj]
            mock_minio.get_object.return_value = mock_resp
            mock_minio_cls.return_value = mock_minio

            mock_extract.return_value = metadata_payload["data"]

            result = await pdf_ingest_node(state)
            df = pd.read_csv(result["source_csv_path"])

            assert len(df) == 1
            assert df.iloc[0]["author"] == "Alumno, Juan"
            assert df.iloc[0]["director"] == "Profesor, Carlos|Dra, Maria"
            assert "Profesor, Carlos" not in df.iloc[0]["author"]


    @pytest.mark.asyncio
    async def test_concurrency_is_bounded_by_semaphore(self, tmp_path):
        """Nunca hay más de `PDF_INGEST_MAX_CONCURRENCY` extracciones en curso a la vez."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        in_flight = 0
        peak = 0

        async def extract(_http, filename, _bytes):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return {"title": filename}

        with patch("core.nodes.ingest_nodes.Minio", return_value=self._minio_with([f"f{i}.pdf" for i in range(6)])), \
             patch("core.nodes.ingest_nodes._extract_metadata", side_effect=extract), \
             patch("core.nodes.ingest_nodes.config.PDF_INGEST_MAX_CONCURRENCY", 2):
            result = await pdf_ingest_node(state)

        assert peak == 2
        assert len(pd.read_csv(result["source_csv_path"])) == 6

    @pytest.mark.asyncio
    async def test_csv_keeps_bucket_order(self, tmp_path):
        """El CSV respeta el orden del listado aunque las extracciones terminen en otro orden."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        names = ["lento.pdf", "medio.pdf", "rapido.pdf"]
        delays = {"lento.pdf": 0.03, "medio.pdf": 0.02, "rapido.pdf": 0.0}

        async def extract(_http, filename, _bytes):
            await asyncio.sleep(delays[filename])
            return {"title": filename}

        with patch("core.nodes.ingest_nodes.Minio", return_value=self._minio_with(names)), \
             patch("core.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            result = await pdf_ingest_node(state)

        assert list(pd.read_csv(result["source_csv_path"])["id"]) == names
