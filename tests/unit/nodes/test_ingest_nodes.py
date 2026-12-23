"""
Tests unitarios para los nodos del subgrafo de Ingesta (packages/bulk_import/nodes/ingest_nodes.py).
"""

import os
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pandas as pd
import httpx
import pytest
import pytest_asyncio
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from minio.error import S3Error
from tenacity import wait_none
from urllib3.exceptions import ProtocolError

from packages.bulk_import.clients.metadata_extractor_client import MetadataExtractorError
from packages.bulk_import.nodes.ingest_nodes import pdf_ingest_node, route_input_source
from packages.bulk_import.state import State
from packages.bulk_import.utils.config import config
from packages.bulk_import.subgraphs.ingest import build_ingest_subgraph


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    """El reintento por PDF (D-A1) no espera de verdad en los tests."""
    monkeypatch.setattr("packages.bulk_import.nodes.ingest_nodes._PDF_RETRY_WAIT", wait_none())


@pytest.fixture(autouse=True)
def _minio_endpoint(monkeypatch):
    """El endpoint de MinIO viene del entorno, sin default en el código (D10): los tests no dependen del .env."""
    monkeypatch.setattr(config, "MINIO_ENDPOINT", "minio.test:9003")


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://extractor/upload")
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(status, request=request))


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
    async def test_missing_bucket_reports_bucket_not_found(self, tmp_path):
        """Sin `minio_bucket` no hay dónde buscar: `MINIO_BUCKET_NOT_FOUND` (fatal), sin consultar a MinIO."""
        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls:
            result = await pdf_ingest_node({"workspace_dir": str(tmp_path)})

        termination = result["termination"]
        assert (termination["kind"], termination["code"]) == ("fatal", "MINIO_BUCKET_NOT_FOUND")
        assert "bucket" in termination["message"]
        mock_minio_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_bucket_not_found_reports_fatal_error(self, tmp_path):
        """Si el bucket no existe en MinIO, se loguea y se reporta `MINIO_BUCKET_NOT_FOUND` (fatal)."""
        state = {
            "workspace_dir": str(tmp_path),
            "minio_bucket": "bucket_fantasma",
        }

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("packages.bulk_import.nodes.ingest_nodes.logger.error") as mock_log_error:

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

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock) as mock_extract:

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
    async def test_empty_bucket_asks_the_operator(self, tmp_path):
        """D3: sin PDFs puede ser un prefijo equivocado → `PDF_NONE_FOUND` para el operador, sin CSV."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion", "minio_prefix": "lote9/"}

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=self._minio_with([])):
            result = await pdf_ingest_node(state)

        err = result["node_errors"]["PDFIngest"]
        assert (err.code, err.category) == ("PDF_NONE_FOUND", "human_recoverable")
        assert err.context == {"bucket": "importacion", "prefix": "lote9/"}
        assert "source_csv_path" not in result
        assert not (tmp_path / "source_from_pdfs.csv").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["bucket_exists", "list_objects"])
    async def test_minio_failure_leaves_the_node(self, tmp_path, method):
        """D13 de H6: el nodo no captura los errores de MinIO, para que corran su RetryPolicy y su clasificador."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls:
            mock_minio_cls.return_value.bucket_exists.return_value = True
            getattr(mock_minio_cls.return_value, method).side_effect = ProtocolError("Connection reset")
            with pytest.raises(ProtocolError):
                await pdf_ingest_node(state)

    @pytest.mark.asyncio
    async def test_invalid_bucket_name_is_a_missing_bucket(self, tmp_path):
        """El SDK lanza ValueError con un nombre inválido: se informa como bucket inexistente, sin consultar a MinIO."""
        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls:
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
        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls:
            getattr(mock_minio_cls.return_value, method).side_effect = error
            graph = await build_ingest_subgraph()
            state = await graph.ainvoke({
                "workspace_dir": str(tmp_path), "input_source_type": "pdf_minio", "minio_bucket": "JAIO", "minio_prefix": "",
            })
        assert state["termination"]["code"] == code

    def test_minio_client_uses_bounded_timeouts_and_configured_endpoint(self):
        """H5/H9: el endpoint sale de `config` y el cliente no hereda los 300 s del SDK."""
        from packages.bulk_import.nodes.ingest_nodes import _build_minio_client

        with patch("packages.bulk_import.nodes.ingest_nodes.config") as cfg:
            cfg.MINIO_ENDPOINT = "minio.test:9000"
            cfg.MINIO_SECURE = False
            cfg.MINIO_ROOT_USER, cfg.MINIO_ROOT_PASSWORD = "u", "p"
            cfg.MINIO_CONNECT_TIMEOUT, cfg.MINIO_READ_TIMEOUT, cfg.MINIO_MAX_RETRIES = 5.0, 60.0, 2
            client = _build_minio_client()

        pool = client._http
        assert client._base_url.host == "minio.test:9000"
        assert (pool.connection_pool_kw["timeout"].connect_timeout, pool.connection_pool_kw["timeout"].read_timeout) == (5.0, 60.0)
        assert pool.connection_pool_kw["retries"].total == 2

    def test_missing_minio_endpoint_raises_value_error(self, monkeypatch):
        """D10: sin `MINIO_ENDPOINT` en el entorno no se arma el cliente, y el error nombra la variable."""
        from packages.bulk_import.nodes.ingest_nodes import _build_minio_client

        monkeypatch.setattr(config, "MINIO_ENDPOINT", "")
        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls:
            with pytest.raises(ValueError, match="MINIO_ENDPOINT"):
                _build_minio_client()
        mock_minio_cls.assert_not_called()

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
                raise MetadataExtractorError("PDF corrupto", 422)
            return {"title": "Ok"}

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=self._minio_with(["a.pdf", "b.pdf"])), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            result = await pdf_ingest_node(state)

        assert "node_errors" not in result and "termination" not in result
        quarantine = pd.read_csv(result["pdf_quarantine_path"])
        assert list(quarantine.columns) == ["object", "code", "message", "detail", "http_status", "attempts"]
        row = quarantine.iloc[0]
        assert (row["object"], row["code"], row["http_status"], row["attempts"]) == ("b.pdf", "PDF_EXTRACTION_FAILED", 422, 1)
        assert "PDF corrupto" in row["message"]
        assert len(pd.read_csv(result["source_csv_path"])) == 1

    @pytest.mark.asyncio
    async def test_all_pdfs_failed_reports_fatal(self, tmp_path):
        """Si fallan todos los PDFs, el nodo reporta `PDF_ALL_FAILED` con una muestra acotada."""
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        names = [f"f{i}.pdf" for i in range(7)]

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=self._minio_with(names)), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock, side_effect=MetadataExtractorError("caído", 500)):
            result = await pdf_ingest_node(state)

        termination = result["termination"]
        assert termination["code"] == "PDF_ALL_FAILED"
        context = termination["cause"].context
        assert (context["total"], context["failed"]) == (7, 7)
        assert len(context["sample"]) == 5
        assert set(context["sample"][0]) == {"object", "code", "message"}
        assert context["sample"][0]["code"] == "PDF_EXTRACTION_FAILED"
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

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio") as mock_minio_cls, \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock) as mock_extract:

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

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=self._minio_with([f"f{i}.pdf" for i in range(6)])), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", side_effect=extract), \
             patch("packages.bulk_import.nodes.ingest_nodes.config.PDF_INGEST_MAX_CONCURRENCY", 2):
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

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=self._minio_with(names)), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            result = await pdf_ingest_node(state)

        assert list(pd.read_csv(result["source_csv_path"])["id"]) == names


# ---------------------------------------------------------------------------
# Falla por PDF: reintento de lo transitorio (D-A1) y cuarentena con su code (H9)
# ---------------------------------------------------------------------------

def _minio_with(objects: list[str]) -> MagicMock:
    return TestPdfIngestNode._minio_with(objects)


class TestPdfItemFailures:
    """Cada PDF reintenta lo transitorio; lo que sigue fallando va a la cuarentena y el lote sigue."""

    @staticmethod
    async def _run(tmp_path, extract, names=("a.pdf", "b.pdf")):
        state = {"workspace_dir": str(tmp_path), "minio_bucket": "importacion"}
        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=_minio_with(list(names))), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            return await pdf_ingest_node(state)

    @pytest.mark.asyncio
    async def test_transient_failure_is_retried_and_recovers(self, tmp_path):
        """Un 503 en el primer intento de `b.pdf` se absorbe: el PDF se extrae en el segundo."""
        calls: dict[str, int] = {}

        async def extract(_http, filename, _bytes):
            calls[filename] = calls.get(filename, 0) + 1
            if filename == "b.pdf" and calls[filename] == 1:
                raise _http_error(503)
            return {"title": filename}

        result = await self._run(tmp_path, extract)

        assert calls == {"a.pdf": 1, "b.pdf": 2}
        assert result["pdf_quarantine_path"] is None
        # D-E: un evento N0 `resolved` solo para el PDF que necesitó reintentos
        assert [(e.level, e.outcome, e.attempts) for e in result["recovery_events"]] == [(0, "resolved", 2)]
        assert len(pd.read_csv(result["source_csv_path"])) == 2

    @pytest.mark.asyncio
    async def test_persistent_transient_failure_goes_to_quarantine(self, tmp_path):
        """Un 503 que no cede agota los 3 intentos y el PDF queda como `PDF_SERVICE_UNAVAILABLE`."""
        calls: dict[str, int] = {}

        async def extract(_http, filename, _bytes):
            calls[filename] = calls.get(filename, 0) + 1
            if filename == "b.pdf":
                raise _http_error(503)
            return {"title": filename}

        result = await self._run(tmp_path, extract)

        assert calls["b.pdf"] == 3
        row = pd.read_csv(result["pdf_quarantine_path"]).iloc[0]
        assert (row["object"], row["code"], row["http_status"], row["attempts"]) == (
            "b.pdf", "PDF_SERVICE_UNAVAILABLE", 503, 3,
        )
        assert "termination" not in result and "node_errors" not in result
        assert [(e.code, e.level, e.outcome, e.attempts) for e in result["recovery_events"]] == [
            ("PDF_SERVICE_UNAVAILABLE", 0, "quarantined", 3),
        ]

    @pytest.mark.asyncio
    async def test_extractor_read_timeout_is_an_item_failure_without_retry(self, tmp_path):
        """D-A2: vencer los 120 s es un problema de ese PDF; reintentarlo triplicaría la espera."""
        calls: dict[str, int] = {}

        async def extract(_http, filename, _bytes):
            calls[filename] = calls.get(filename, 0) + 1
            if filename == "b.pdf":
                raise httpx.ReadTimeout("timed out")
            return {"title": filename}

        result = await self._run(tmp_path, extract)

        assert calls["b.pdf"] == 1
        row = pd.read_csv(result["pdf_quarantine_path"]).iloc[0]
        assert (row["code"], row["attempts"]) == ("PDF_EXTRACTION_TIMEOUT", 1)

    @pytest.mark.asyncio
    async def test_object_removed_from_minio_goes_to_quarantine(self, tmp_path):
        """El PDF se borró entre el listado y la descarga: `PDF_OBJECT_MISSING`."""
        minio = _minio_with(["a.pdf", "b.pdf"])
        missing = S3Error(response=None, code="NoSuchKey", message="m", resource="/b.pdf", request_id="1", host_id="h")
        ok = MagicMock(read=MagicMock(return_value=b"%PDF"))
        minio.get_object.side_effect = lambda _bucket, name: (_ for _ in ()).throw(missing) if name == "b.pdf" else ok

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=minio), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock, return_value={"title": "Ok"}):
            result = await pdf_ingest_node({"workspace_dir": str(tmp_path), "minio_bucket": "importacion"})

        row = pd.read_csv(result["pdf_quarantine_path"]).iloc[0]
        assert (row["object"], row["code"]) == ("b.pdf", "PDF_OBJECT_MISSING")

    @pytest.mark.asyncio
    async def test_extractor_credentials_rejected_escape_the_node(self, tmp_path):
        """Ítem 8: un 401 no es un problema del PDF; escapa sin reintentos y sin cuarentena."""
        calls = 0

        async def extract(_http, filename, _bytes):
            nonlocal calls
            calls += 1
            raise _http_error(401)

        with pytest.raises(httpx.HTTPStatusError):
            await self._run(tmp_path, extract, names=("a.pdf",))
        assert calls == 1
        assert not (tmp_path / "pdf_quarantine.csv").exists()

    @pytest.mark.asyncio
    async def test_extractor_credentials_rejected_are_fatal_in_the_graph(self, tmp_path):
        """En el grafo real, el `error_handler` lo traduce a `PDF_EXTRACTOR_AUTH_REJECTED` (fatal)."""
        async def extract(_http, filename, _bytes):
            raise _http_error(403)

        with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=_minio_with(["a.pdf"])), \
             patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", side_effect=extract):
            graph = await build_ingest_subgraph()
            state = await graph.ainvoke({
                "workspace_dir": str(tmp_path), "input_source_type": "pdf_minio", "minio_bucket": "importacion",
            })

        assert (state["termination"]["kind"], state["termination"]["code"]) == ("fatal", "PDF_EXTRACTOR_AUTH_REJECTED")

    @pytest.mark.asyncio
    async def test_unexpected_error_is_not_quarantined(self, tmp_path):
        """Un bug al mapear la respuesta no es una falla del PDF: se propaga (nivel 3)."""
        async def extract(_http, filename, _bytes):
            return {"title": filename}

        with patch("packages.bulk_import.nodes.ingest_nodes._map_metadata", side_effect=KeyError("title")), \
             pytest.raises(KeyError):
            await self._run(tmp_path, extract, names=("a.pdf",))
        assert not (tmp_path / "pdf_quarantine.csv").exists()

    @pytest.mark.asyncio
    async def test_escaping_error_cancels_pdfs_in_flight(self, tmp_path):
        """Si un PDF escapa, los que siguen en curso se cancelan en vez de seguir llamando al extractor."""
        finished: list[str] = []

        async def extract(_http, filename, _bytes):
            if filename == "a.pdf":
                raise _http_error(401)
            await asyncio.sleep(0.5)
            finished.append(filename)
            return {"title": filename}

        with pytest.raises(httpx.HTTPStatusError):
            await self._run(tmp_path, extract)
        await asyncio.sleep(0.6)
        assert finished == []


# ---------------------------------------------------------------------------
# ErrorReview[PDFIngest] con PDF_NONE_FOUND (D3), en un grafo con checkpointer
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def empty_location_flow(tmp_path):
    """
    Subgrafo de ingesta real dentro de un padre con `InMemorySaver`. MinIO solo tiene PDFs en
    `lote1/`; la curación y la validación son stubs (no hay LLM).
    """
    minio = _minio_with([])
    minio.list_objects.side_effect = lambda _bucket, prefix, recursive: (
        [MagicMock(object_name="lote1/a.pdf")] if prefix == "lote1/" else []
    )

    async def passthrough(_state):
        return {}

    with patch("packages.bulk_import.nodes.ingest_nodes.Minio", return_value=minio), \
         patch("packages.bulk_import.nodes.ingest_nodes._extract_metadata", new_callable=AsyncMock, return_value={"title": "Ok"}), \
         patch("packages.bulk_import.subgraphs.ingest.curate_metadata_node", passthrough), \
         patch("packages.bulk_import.subgraphs.ingest.validate_input_csvs_node", passthrough):
        parent = StateGraph(State)
        parent.add_node("Ingest", await build_ingest_subgraph())
        parent.add_edge(START, "Ingest")
        parent.add_edge("Ingest", END)
        graph = parent.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "pdf-none-found"}}

        async def run(value):
            return await graph.ainvoke(value, config)

        first = await run({
            "workspace_dir": str(tmp_path), "input_source_type": "pdf_minio",
            "minio_bucket": "importacion", "minio_prefix": "lote9/",
        })
        run.first = first
        yield run


@pytest.mark.asyncio
async def test_no_pdfs_asks_the_operator(empty_location_flow):
    payload = empty_location_flow.first["__interrupt__"][0].value
    assert payload["kind"] == "error_review"
    assert {"change_location", "confirm_empty", "abort"} <= {o["id"] for o in payload["options"]}
    change = next(o for o in payload["options"] if o["id"] == "change_location")
    assert "minio_prefix" in change["fields_schema"]["properties"]


@pytest.mark.asyncio
async def test_change_location_retries_with_the_new_prefix(empty_location_flow):
    result = await empty_location_flow(Command(resume={"option_id": "change_location", "values": {"minio_prefix": "lote1/"}}))

    # D-E: el error, la decisión del operador y el éxito posterior, una sola vez cada uno
    assert [(e.code, e.level, e.outcome) for e in result["recovery_events"]] == [
        ("PDF_NONE_FOUND", 2, "reported"), ("PDF_NONE_FOUND", 2, "retried"), ("PDF_NONE_FOUND", 2, "resolved"),
    ]

    assert "__interrupt__" not in result
    assert result["minio_prefix"] == "lote1/" and result["minio_bucket"] == "importacion"
    assert "PDFIngest" not in (result.get("node_errors") or {})
    assert result.get("termination") is None
    assert list(pd.read_csv(result["source_csv_path"])["id"]) == ["lote1/a.pdf"]


@pytest.mark.asyncio
async def test_confirm_empty_ends_as_an_empty_batch(empty_location_flow):
    result = await empty_location_flow(Command(resume={"option_id": "confirm_empty"}))

    termination = result["termination"]
    assert (termination["kind"], termination["code"], termination["phase"]) == ("empty_batch", "EMPTY_BATCH", "Ingest")
    assert [e.outcome for e in result["recovery_events"]] == ["reported", "empty_batch"]
    assert "PDFIngest" not in (result.get("node_errors") or {})


@pytest.mark.asyncio
async def test_abort_ends_as_a_human_abort(empty_location_flow):
    result = await empty_location_flow(Command(resume={"option_id": "abort"}))

    assert (result["termination"]["kind"], result["termination"]["code"]) == ("human_abort", "OPERATOR_ABORTED")
    assert [e.outcome for e in result["recovery_events"]] == ["reported", "aborted"]
