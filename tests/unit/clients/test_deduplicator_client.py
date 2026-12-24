"""
Tests unitarios para DeduplicatorClient (packages/clients/deduplicator.py).

Verifica:
  - Inicialización y herencia de JwtRestClient.
  - Autenticación lazy con inyección del header 'Authorization: Bearer <token>'.
  - Manejo de errores de conexión y respuestas no-200 (códigos 4xx, 5xx, estados FAILED y CANCELLED).
  - Timeout en polling de deduplicación lanzando JobTimedOut.
  - Ejecución exitosa completa con mocks de red (upload de CSVs, polling FINISHED y descarga de resultados).
"""

from __future__ import annotations

from pathlib import Path
from contextlib import nullcontext
from unittest.mock import MagicMock, patch
import pytest
import httpx

from packages.clients.deduplicator import DeduplicatorClient
from packages.clients.errors import (
    DataRejected,
    JobTimedOut,
    RequestRejected,
    ResourceNotFound,
    ServiceFailed,
    ServiceNotConfigured,
    ServiceUnavailable,
)
from packages.clients.jwt_rest import JwtRestClient


class TestDeduplicatorClientInitialization:
    """Verifica herencia, atributos por defecto y parametrización."""

    def test_inherits_from_jwt_rest_client(self):
        client = DeduplicatorClient()
        assert isinstance(client, JwtRestClient)
        assert client.service == "deduplicator"

    def test_default_configuration_values(self):
        client = DeduplicatorClient()
        assert client.poll_interval == 2.0
        assert client.poll_timeout is None      # sin tope absoluto: se espera mientras el job avance
        assert client.stall_timeout is None     # se calcula con los tamaños de los CSV
        assert client._authenticated is False
        assert isinstance(client._session, httpx.AsyncClient)

    def test_custom_configuration_values(self):
        client = DeduplicatorClient(
            base_url="http://dedup-srv:8000/",
            poll_interval=1.0,
            poll_timeout=60.0,
        )
        assert client.base_url == "http://dedup-srv:8000"
        assert client.poll_interval == 1.0
        assert client.poll_timeout == 60.0


class TestDeduplicatorClientAuthentication:
    """Verifica el flujo de login y manejo de credenciales."""

    @pytest.mark.asyncio
    async def test_lazy_login_sets_auth_bearer_header(self):
        client = DeduplicatorClient(base_url="http://localhost:8000")
        assert client._authenticated is False

        mock_login_resp = MagicMock(spec=httpx.Response)
        mock_login_resp.is_success = True
        mock_login_resp.status_code = 200
        mock_login_resp.json.return_value = {"access": "dedup-jwt-token-abc"}

        with patch.object(client._session, "post", return_value=mock_login_resp) as mock_post, \
             nullcontext():
            client.username = "dedup_user"
            client.password = "dedup_password"

            await client._ensure_authenticated()

            assert client._authenticated is True
            assert client._session.headers.get("Authorization") == "Bearer dedup-jwt-token-abc"
            mock_post.assert_called_once_with(
                "http://localhost:8000/api/auth/login/",
                json={"username": "dedup_user", "password": "dedup_password"},
            )

            # Lazy auth: no debe volver a autenticar si ya lo está
            await client._ensure_authenticated()
            assert mock_post.call_count == 1

    @pytest.mark.asyncio
    async def test_login_missing_credentials_raises_deduplicator_api_error(self):
        client = DeduplicatorClient()
        with nullcontext():
            client.username = None
            client.password = None

            with pytest.raises(ServiceNotConfigured, match="Faltan las credenciales"):
                await client.login()


class TestDeduplicatorClientErrorHandling:
    """Verifica manejo de errores de conexión, códigos no-200 y fallas de job."""

    @pytest.mark.asyncio
    async def test_connection_error_on_submit_is_service_unavailable(self, tmp_path: Path):
        client = DeduplicatorClient(base_url="http://localhost:8000")
        f1 = tmp_path / "f1.csv"
        f2 = tmp_path / "f2.csv"
        f1.write_text("a,b\n1,2")
        f2.write_text("a,b\n1,2")

        with patch.object(client, "_ensure_authenticated"), \
             patch.object(client._session, "post", side_effect=httpx.ConnectError("Connection refused")):
            with pytest.raises(ServiceUnavailable):
                await client._submit_job(str(f1), str(f2), "test_source", multithread=False)

    @pytest.mark.asyncio
    async def test_long_source_name_is_truncated_to_the_backend_limit(self, tmp_path: Path):
        """`description` > 255 caracteres daba `400`: se recorta antes de enviar."""
        import json

        client = DeduplicatorClient(base_url="http://localhost:8000")
        f1 = tmp_path / "f1.csv"
        f2 = tmp_path / "f2.csv"
        f1.write_text("a,b\n1,2")
        f2.write_text("a,b\n1,2")

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = True
        mock_resp.json.return_value = {"id": 7}

        with patch.object(client, "_ensure_authenticated"), \
             patch.object(client._session, "post", return_value=mock_resp) as post:
            await client._submit_job(str(f1), str(f2), "x" * 400, multithread=False)

        description = json.loads(post.call_args.kwargs["data"]["description"])
        assert len(description) == 255
        assert description.startswith("Deduplicación x")

    @pytest.mark.asyncio
    async def test_non_200_response_on_submit_raises_deduplicator_api_error(self, tmp_path: Path):
        client = DeduplicatorClient(base_url="http://localhost:8000")
        f1 = tmp_path / "f1.csv"
        f2 = tmp_path / "f2.csv"
        f1.write_text("a,b\n1,2")
        f2.write_text("a,b\n1,2")

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = False
        mock_resp.status_code = 400
        mock_resp.text = "Bad Request: CSVs malformados"

        with patch.object(client, "_ensure_authenticated"), \
             patch.object(client._session, "post", return_value=mock_resp):
            with pytest.raises(RequestRejected, match="Error al enviar la deduplicación: HTTP 400") as info:
                await client._submit_job(str(f1), str(f2), "test_source", multithread=False)
        # El backend no nombra un archivo: rechazó el pedido, no los datos
        assert not isinstance(info.value, DataRejected)

    @pytest.mark.asyncio
    async def test_400_naming_a_csv_is_a_data_rejection(self, tmp_path: Path):
        """El cliente interpreta el formato de error del backend (spec 018, D5): archivo, fila y campo."""
        client = DeduplicatorClient(base_url="http://localhost:8000")
        f1 = tmp_path / "f1.csv"
        f2 = tmp_path / "f2.csv"
        f1.write_text("a,b\n1,2")
        f2.write_text("a,b\n1,2")

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = False
        mock_resp.status_code = 400
        mock_resp.text = '{"error": "En csv_file2 (fila 4): el campo obligatorio \'author\' no puede estar vacío."}'

        with patch.object(client, "_ensure_authenticated"), \
             patch.object(client._session, "post", return_value=mock_resp):
            with pytest.raises(DataRejected) as info:
                await client._submit_job(str(f1), str(f2), "test_source", multithread=False)

        assert (info.value.file, info.value.row, info.value.field) == ("csv_file2", 4, "author")
        assert info.value.http_status == 400 and info.value.service == "deduplicator"
        assert str(info.value).startswith("El deduplicador rechazó un CSV: En csv_file2 (fila 4)")

    @pytest.mark.asyncio
    async def test_non_200_response_on_status_polling_raises_deduplicator_api_error(self):
        client = DeduplicatorClient(base_url="http://localhost:8000", poll_interval=0.01)

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = False
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"

        with patch.object(client._session, "get", return_value=mock_resp):
            with pytest.raises(ServiceFailed, match="Error al consultar el estado de la deduplicación 55: HTTP 500"):
                await client._wait_for_job(job_id=55)

    @pytest.mark.asyncio
    async def test_non_200_response_on_download_results_raises_deduplicator_api_error(self):
        client = DeduplicatorClient(base_url="http://localhost:8000")

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = False
        mock_resp.status_code = 404
        mock_resp.text = "Resultado no encontrado"

        with patch.object(client._session, "get", return_value=mock_resp):
            with pytest.raises(ResourceNotFound, match="Error al descargar el resultado de la deduplicación"):
                await client._download_results(job_id=55)

    @pytest.mark.asyncio
    async def test_job_failed_status_raises_deduplicator_api_error(self):
        client = DeduplicatorClient(base_url="http://localhost:8000", poll_interval=0.01)

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = True
        mock_resp.json.return_value = {
            "status": "FAILED",
            "progress": 25.0,
            "observations": "Error de memoria en el clustering TF-IDF",
        }

        with patch.object(client._session, "get", return_value=mock_resp):
            with pytest.raises(ServiceFailed, match="falló en el servidor: Error de memoria"):
                await client._wait_for_job(job_id=88)

    @pytest.mark.asyncio
    async def test_job_cancelled_status_raises_deduplicator_api_error(self):
        client = DeduplicatorClient(base_url="http://localhost:8000", poll_interval=0.01)

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = True
        mock_resp.json.return_value = {
            "status": "CANCELLED",
            "progress": 10.0,
        }

        with patch.object(client._session, "get", return_value=mock_resp):
            with pytest.raises(ServiceFailed, match="fue cancelada"):
                await client._wait_for_job(job_id=99)


class TestDeduplicatorClientPollingTimeout:
    """Verifica el timeout durante el polling de deduplicación."""

    @pytest.mark.asyncio
    async def test_polling_timeout_raises_deduplicator_api_error(self):
        client = DeduplicatorClient(
            base_url="http://localhost:8000",
            poll_interval=0.01,
            poll_timeout=0.03,
        )

        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.is_success = True
        mock_resp.json.return_value = {"status": "IN_PROGRESS", "progress": 50.0}

        with patch.object(client._session, "get", return_value=mock_resp):
            with pytest.raises(JobTimedOut, match="La deduplicación 77 no terminó") as info:
                await client._wait_for_job(job_id=77)
            assert info.value.job_id == 77


class TestDeduplicatorClientFullFlow:
    """Verifica la ejecución exitosa completa con simulación de toda la secuencia."""

    @pytest.mark.asyncio
    async def test_full_successful_execution_with_mocks(self, tmp_path: Path):
        client = DeduplicatorClient(
            base_url="http://localhost:8000",
            poll_interval=0.01,
            poll_timeout=1.0,
        )

        sedici_csv = tmp_path / "sedici_input.csv"
        source_csv = tmp_path / "source_input.csv"
        sedici_csv.write_text("id,title,author\n1,Titulo Sedici,Autor A")
        source_csv.write_text("id,title,author\n2,Titulo Origen,Autor B")

        # Mock Login
        login_resp = MagicMock(spec=httpx.Response)
        login_resp.is_success = True
        login_resp.status_code = 200
        login_resp.json.return_value = {"access": "valid-dedup-token"}

        # Mock Submit
        submit_resp = MagicMock(spec=httpx.Response)
        submit_resp.is_success = True
        submit_resp.status_code = 200
        submit_resp.json.return_value = {"id": 120}

        # Mock Status Polling: primero IN_PROGRESS, luego FINISHED
        poll_in_progress = MagicMock(spec=httpx.Response)
        poll_in_progress.is_success = True
        poll_in_progress.json.return_value = {"status": "IN_PROGRESS", "progress": 40.0}

        poll_finished = MagicMock(spec=httpx.Response)
        poll_finished.is_success = True
        poll_finished.json.return_value = {"status": "FINISHED", "progress": 100.0}

        status_sequence = [poll_in_progress, poll_finished]

        # Mock Download Results
        expected_results = b"id_source,id_sedici,dedup_status\n2,,UNIQUE\n"
        results_resp = MagicMock(spec=httpx.Response)
        results_resp.is_success = True
        results_resp.status_code = 200
        results_resp.content = expected_results

        def mock_post(url, *args, **kwargs):
            if "/api/auth/login/" in url:
                return login_resp
            if "/api/tool/deduplicator/" in url:
                return submit_resp
            raise ValueError(f"URL inesperada: {url}")

        def mock_get(url, *args, **kwargs):
            if "/api/tool/deduplicator/jobs/120/results/" in url:
                return results_resp
            if "/api/tool/deduplicator/jobs/120/" in url:
                return status_sequence.pop(0)
            raise ValueError(f"URL inesperada: {url}")

        with patch.object(client._session, "post", side_effect=mock_post), \
             patch.object(client._session, "get", side_effect=mock_get), \
             nullcontext():
            client.username = "dedup_user"
            client.password = "dedup_pass"

            results = await client.detect_duplicates(
                csv_file1_path=str(sedici_csv),
                csv_file2_path=str(source_csv),
                source_name="unlp_springer",
                multithread=True,
            )

            assert results == expected_results
            assert client._authenticated is True
            assert client._session.headers["Authorization"] == "Bearer valid-dedup-token"
