"""
Tests unitarios de la fase F2 de H4: perfiles, `is_transient`, clasificadores,
router de escalamiento y `error_handler`.

Las funciones puras se prueban directo. El `error_handler` se prueba en grafos
mínimos compilados, con nodos que lanzan excepciones controladas: así se verifica
la interacción real con `RetryPolicy` y `Command(goto)` de LangGraph 1.2, sin
servicios ni el pipeline completo.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Optional, TypedDict
from unittest.mock import MagicMock

import httpx
import openai
import pytest
import requests
from langchain_core.exceptions import OutputParserException
from langgraph.errors import NodeTimeoutError
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy
from litellm.types.router import RouterRateLimitError
from minio.error import S3Error
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

from packages.bulk_import.errors.catalog import ERROR_CODES
from packages.bulk_import.errors.classifiers import classify_deduplicate, classify_llm, classify_pdf_ingest, crosswalk_classifier
from packages.bulk_import.errors.contract import ErrorCategory, ErrorContract
from packages.bulk_import.errors.escalation import (
    error_destinations,
    escalation_target,
    make_error_router,
)
from packages.bulk_import.errors.handler import error_handler
from packages.bulk_import.errors.intent import CONTINUE, RETRY, TERMINATE, resume_at
from packages.bulk_import.errors.profiles import (
    NODE_PROFILES,
    NodeKind,
    get_profile,
    node_options,
    phase_of,
    resolve_intent,
    review_node_name,
    reviewed_node,
)
from packages.bulk_import.errors.report import build_error, escalate, merge_node_errors
from packages.bulk_import.errors.transient import is_transient
from packages.bulk_import.utils.llm_errors import LLMNotConfiguredError
from packages.bulk_import.subgraphs.crosswalk_dedup import build_crosswalk_dedup_subgraph
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph
from packages.bulk_import.subgraphs.export import build_export_subgraph
from packages.bulk_import.subgraphs.ingest import build_ingest_subgraph
from packages.clients.deduplicator import as_data_rejection
from packages.clients.errors import (
    AuthRejected,
    DataRejected,
    JobTimedOut,
    ProtocolMismatch,
    RequestRejected,
    ServiceError,
    ServiceFailed,
    ServiceNotConfigured,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.clients.http import error_for_response


def _http_error(status: int) -> requests.HTTPError:
    response = MagicMock(spec=requests.Response)
    response.status_code = status
    return requests.HTTPError(response=response)


def _service_response(service: str, status: int, text: str = "", job_id: Optional[int] = None) -> ServiceError:
    """La excepción que lanza el cliente de `service` ante esa respuesta (spec 018, D3 y D5)."""
    request = httpx.Request("POST", "http://backend.test/api/tool/")
    exc = error_for_response(service, httpx.Response(status, text=text, request=request), "Error", job_id=job_id)
    if service == "deduplicator" and isinstance(exc, RequestRejected):
        return as_data_rejection(exc)
    return exc


def _s3_error(code: str) -> S3Error:
    return S3Error(response=None, code=code, message="m", resource="r", request_id="1", host_id="h")


# ---------------------------------------------------------------------------
# is_transient
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (requests.ConnectionError("down"), True),
        (requests.Timeout("slow"), True),
        (requests.ReadTimeout("slow"), True),
        (_http_error(503), True),
        (_http_error(429), True),
        (_http_error(500), False),           # el servicio respondió y falló
        (_http_error(404), False),
        (ServiceUnavailable("deduplicator", "x", http_status=502), True),
        (RequestRejected("deduplicator", "x", http_status=400), False),
        (ServiceFailed("deduplicator", "falló en el servidor"), False),
        (ServiceTimeout("crosswalk", "x"), True),
        (httpx.ConnectError("down"), True),
        (httpx.ReadTimeout("slow"), True),
        (httpx.RemoteProtocolError("cortado"), True),
        (httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://s"), response=httpx.Response(503)), True),
        (httpx.HTTPStatusError("x", request=httpx.Request("GET", "http://s"), response=httpx.Response(500)), False),
        (httpx.UnsupportedProtocol("ftp"), False),
        # Reintentar el nodo reenviaría el job entero (H7): se revisa, no se reintenta
        (NodeTimeoutError("Deduplicate", 481.0, kind="run", run_timeout=480.0), False),
        (RuntimeError("x"), False),
        (ValueError("x"), False),
        (OSError("x"), False),
    ],
)
def test_is_transient(exc: BaseException, expected: bool):
    assert is_transient(exc) is expected


# ---------------------------------------------------------------------------
# Clasificadores
# ---------------------------------------------------------------------------

# Escenarios de crosswalk y deduplicación de punta a punta (spec 018, R1): lo que responde el
# servicio → la excepción que lanza el cliente → el code. Son los mismos escenarios que se
# clasificaban antes leyendo el status HTTP en el grafo; los marcados con D4 cambiaron de code a
# propósito.
_DEDUP_ROW = '{"error": "En csv_file2 (fila 4): el campo obligatorio \'author\' no puede estar vacío."}'
_DEDUP_SCENARIOS = [
    # 400 sobre un CSV (mensajes reales del backend develop)
    (_service_response("deduplicator", 400, _DEDUP_ROW), "DEDUP_DATA_REJECTED"),
    (_service_response("deduplicator", 400, '{"error": "El csv_file1 no contiene registros de datos"}'), "DEDUP_DATA_REJECTED"),
    (_service_response(
        "deduplicator", 400, "{\"error\": \"Faltan metadatos obligatorios ['title', 'author', 'date', 'id', 'type']\"}",
    ), "DEDUP_DATA_REJECTED"),
    # 400 sobre el pedido: bug del cliente
    (_service_response(
        "deduplicator", 400, '{"error": "La descripción no puede superar los 255 caracteres (tiene 300)"}',
    ), "DEDUP_REQUEST_INVALID"),
    # Credenciales
    (_service_response("deduplicator", 401), "DEDUP_AUTH_REJECTED"),
    (_service_response("deduplicator", 403), "DEDUP_AUTH_REJECTED"),
    (ServiceNotConfigured("deduplicator", "Faltan las credenciales"), "DEDUP_AUTH_REJECTED"),
    # Fallas del servicio que no son de datos
    (_service_response("deduplicator", 500), "DEDUP_JOB_FAILED"),
    (_service_response("deduplicator", 404, job_id=3), "DEDUP_JOB_FAILED"),
    (ServiceFailed("deduplicator", "La deduplicación 3 falló en el servidor", job_id=3), "DEDUP_JOB_FAILED"),
    (ServiceFailed("deduplicator", "La deduplicación 3 fue cancelada.", job_id=3), "DEDUP_JOB_FAILED"),
    # El servicio no habla el protocolo esperado: reintentar no lo arregla
    (ProtocolMismatch("deduplicator", "La respuesta no contiene el id del job"), "DEDUP_PROTOCOL_ERROR"),
    (_service_response("deduplicator", 404), "DEDUP_PROTOCOL_ERROR"),
    (_service_response("deduplicator", 405), "DEDUP_PROTOCOL_ERROR"),
    # Servicio caído
    (_service_response("deduplicator", 503), "DEDUP_SERVICE_UNAVAILABLE"),
    (ServiceTimeout("deduplicator", "no respondió a tiempo"), "DEDUP_SERVICE_UNAVAILABLE"),
    # D4: antes `DEDUP_JOB_FAILED` (revisión); reintentar el mismo pedido da el mismo rechazo
    (_service_response("deduplicator", 409), "DEDUP_REQUEST_INVALID"),
    # D4: antes la URL faltante daba `DEDUP_JOB_FAILED`
    (ServiceNotConfigured("deduplicator", "Falta la URL"), "DEDUP_AUTH_REJECTED"),
]

_CROSSWALK_SCENARIOS = [
    (_service_response("crosswalk", 401), "CROSSWALK_AUTH_REJECTED"),
    (_service_response("crosswalk", 403), "CROSSWALK_AUTH_REJECTED"),
    (ServiceNotConfigured("crosswalk", "Faltan las credenciales"), "CROSSWALK_AUTH_REJECTED"),
    (_service_response("crosswalk", 400), "CROSSWALK_REQUEST_INVALID"),
    (_service_response("crosswalk", 404), "CROSSWALK_PROTOCOL_ERROR"),
    (ProtocolMismatch("crosswalk", "La respuesta no contiene 'id'"), "CROSSWALK_PROTOCOL_ERROR"),
    # El job se perdió en el servidor: enviarlo de nuevo puede funcionar
    (_service_response("crosswalk", 404, job_id=3), "CROSSWALK_JOB_FAILED"),
    (_service_response("crosswalk", 500), "CROSSWALK_JOB_FAILED"),
    (ServiceFailed("crosswalk", "El crosswalk 3 falló en el servidor", job_id=3), "CROSSWALK_JOB_FAILED"),
    (_service_response("crosswalk", 503), "CROSSWALK_SERVICE_UNAVAILABLE"),
    (JobTimedOut("crosswalk", "El crosswalk 3 no terminó", job_id=3), "CROSSWALK_JOB_TIMEOUT"),
    # D4: antes `CROSSWALK_JOB_FAILED`
    (_service_response("crosswalk", 413), "CROSSWALK_REQUEST_INVALID"),
    (ServiceNotConfigured("crosswalk", "Falta la URL"), "CROSSWALK_AUTH_REJECTED"),
]


class TestClassifiers:

    def test_dedup_transient(self):
        result = classify_deduplicate(ServiceUnavailable("deduplicator", "down"), {"dedup_output_csv_path": "/r/out.csv"})
        assert result.code == "DEDUP_SERVICE_UNAVAILABLE"
        assert result.context["output_path"] == "/r/out.csv"

    def test_dedup_job_failure_keeps_structured_attrs(self):
        exc = ServiceFailed("deduplicator", "falló", job_id=9, detail="columna vacía")
        result = classify_deduplicate(exc, {})
        assert result.code == "DEDUP_JOB_FAILED"
        assert result.context["job_id"] == 9 and result.context["detail"] == "columna vacía"

    @pytest.mark.parametrize("exc, code", _DEDUP_SCENARIOS)
    def test_dedup_classification_table(self, exc, code):
        result = classify_deduplicate(exc, {})
        assert result.code == code
        build_error(result.code, "Deduplicate", result.message, **result.context)

    def test_dedup_rejection_is_parsed_for_the_review(self):
        exc = _service_response(
            "deduplicator", 400,
            '{"error": "En csv_file1 (fila 3): el campo obligatorio \'author\' no contiene autores válidos tras normalizar."}',
        )
        assert isinstance(exc, DataRejected)
        context = classify_deduplicate(exc, {}).context
        assert (context["file"], context["row"], context["field"]) == ("csv_file1", 3, "author")
        assert context["backend_message"].startswith("En csv_file1 (fila 3)")

    def test_missing_columns_rejection_names_the_columns(self):
        exc = _service_response(
            "deduplicator", 400, "{\"error\": \"En csv_file2: faltan las columnas obligatorias ['title', 'author']\"}",
        )
        context = classify_deduplicate(exc, {}).context
        assert (context["file"], context["field"]) == ("csv_file2", "title, author")

    def test_node_timeouts(self):
        timeout = NodeTimeoutError("N", 1.0, kind="run", run_timeout=1.0)
        assert classify_deduplicate(timeout, {}).code == "DEDUP_JOB_TIMEOUT"
        assert crosswalk_classifier("a", "b")(timeout, {"a": "/a", "b": "/b"}).code == "CROSSWALK_JOB_TIMEOUT"

    def test_dspace_node_timeouts(self):
        timeout = NodeTimeoutError("N", 1.0, kind="run", run_timeout=1.0)
        expected = {
            "ValidateDspaceTarget": "DSPACE_UNAVAILABLE",
            "DryRunImport": "DRY_RUN_FAILED",
            "ImportToDspace": "IMPORT_OUTCOME_UNKNOWN",
        }
        for node, code in expected.items():
            assert get_profile(node).classifier(timeout, {"dspace_collection": "c"}).code == code

    @pytest.mark.parametrize("exc_class", [ServiceUnavailable, ServiceTimeout, ServiceFailed])
    def test_dspace_down_is_classified_except_in_the_pivot(self, exc_class):
        """Validate y DryRun dejan escapar el error para su RetryPolicy; ImportToDspace lo decide adentro."""
        exc = exc_class("dspace", "caído", http_status=503)
        for node in ("ValidateDspaceTarget", "DryRunImport"):
            result = get_profile(node).classifier(exc, {"dspace_collection": "c"})
            assert (result.code, result.context["http_status"]) == ("DSPACE_UNAVAILABLE", 503)
        assert get_profile("ImportToDspace").classifier(exc, {"dspace_collection": "c"}) is None

    def test_polling_timeout_is_a_job_timeout_not_a_data_error(self):
        """H5: el job que no termina no es un rechazo de datos: no va al agente LLM de N1."""
        dedup = JobTimedOut("deduplicator", "La deduplicación 7 no avanzó", job_id=7)
        assert classify_deduplicate(dedup, {}).code == "DEDUP_JOB_TIMEOUT"
        assert classify_deduplicate(dedup, {}).context["job_id"] == 7

    def test_polling_timeout_is_not_retried_by_the_node(self):
        """Reintentar el nodo reenviaría el job (H7): el timeout de polling no es transitorio."""
        assert is_transient(JobTimedOut("deduplicator", "t")) is False

    def test_dedup_unknown_exception(self):
        assert classify_deduplicate(KeyError("x"), {}) is None

    def test_library_errors_are_not_classified(self):
        """Los clientes traducen la red (spec 018): un error de librería que llega crudo es un bug."""
        assert classify_deduplicate(requests.ConnectionError("x"), {}) is None
        assert crosswalk_classifier("a", "b")(httpx.UnsupportedProtocol("ftp"), {}) is None

    def test_crosswalk(self):
        classify = crosswalk_classifier("source_csv_path", "source_crosswalk_config")
        state = {"source_csv_path": "/in.csv", "source_crosswalk_config": "/cfg.json"}
        failed = classify(ServiceFailed("crosswalk", "x", job_id=3, detail="mal"), state)
        assert failed.code == "CROSSWALK_JOB_FAILED"
        assert failed.context["input_path"] == "/in.csv" and failed.context["config_path"] == "/cfg.json"
        assert classify(ServiceTimeout("crosswalk", "lento"), state).code == "CROSSWALK_SERVICE_UNAVAILABLE"
        assert classify(ValueError(), state) is None

    @pytest.mark.parametrize(("exc", "code"), _CROSSWALK_SCENARIOS)
    def test_crosswalk_classification_table(self, exc, code):
        result = crosswalk_classifier("a", "b")(exc, {"a": "/a", "b": "/b"})
        assert result.code == code
        build_error(result.code, "N", result.message, **result.context)

    @pytest.mark.parametrize(("exc", "code"), [
        (MaxRetryError(None, "/", ConnectTimeoutError(None, "lento")), "MINIO_TIMEOUT"),
        (MaxRetryError(None, "/", NewConnectionError(None, "rechazada")), "MINIO_SERVICE_UNAVAILABLE"),
        (_s3_error("SlowDown"), "MINIO_SERVICE_UNAVAILABLE"),
        (_s3_error("AccessDenied"), "MINIO_AUTH_REJECTED"),
        (_s3_error("InvalidAccessKeyId"), "MINIO_AUTH_REJECTED"),
        (_s3_error("NoSuchBucket"), "MINIO_BUCKET_NOT_FOUND"),
        (_s3_error("InvalidBucketName"), "MINIO_BUCKET_NOT_FOUND"),
    ])
    def test_minio_classification_table(self, exc, code):
        result = classify_pdf_ingest(exc, {"minio_bucket": "b"})
        assert result.code == code
        build_error(result.code, "PDFIngest", result.message, **result.context)

    def test_minio_unknown_errors_are_not_classified(self):
        assert classify_pdf_ingest(KeyError("x"), {}) is None
        assert classify_pdf_ingest(_s3_error("MalformedXML"), {}) is None

    @pytest.mark.parametrize(("exc", "code"), [
        (LLMNotConfiguredError("sin API keys"), "LLM_UNAVAILABLE"),
        (openai.APIConnectionError(request=httpx.Request("POST", "http://llm")), "LLM_UNAVAILABLE"),
        (RouterRateLimitError(model="m", cooldown_time=60, enable_pre_call_checks=False, cooldown_list=[]), "LLM_UNAVAILABLE"),
        (OutputParserException("no es JSON"), "LLM_OUTPUT_INVALID"),
    ])
    def test_llm_classification_table(self, exc, code):
        result = classify_llm(exc, {})
        assert result.code == code
        assert ERROR_CODES[code].category is ErrorCategory.FATAL

    def test_every_llm_node_recognizes_llm_failures(self):
        """D15: ningún nodo con LLM queda sin clasificador para un fallback agotado."""
        for node, profile in NODE_PROFILES.items():
            if profile.kind is NodeKind.LLM:
                state = {"source_csv_path": "/a", "source_crosswalk_config": "/b"}
                assert profile.classifier(LLMNotConfiguredError("x"), state).code == "LLM_UNAVAILABLE", node

    @pytest.mark.parametrize(
        ("classify", "exc", "state"),
        [
            (classify_deduplicate, ServiceUnavailable("deduplicator", "x"), {}),
            (classify_deduplicate, RequestRejected("deduplicator", "x", http_status=400, job_id=1, detail="d"), {}),
            (crosswalk_classifier("a", "b"), ServiceFailed("crosswalk", "x"), {"a": "/a", "b": "/b"}),
            (classify_deduplicate, NodeTimeoutError("N", 1.0, kind="run", run_timeout=1.0), {}),
            (classify_deduplicate, JobTimedOut("deduplicator", "t", job_id=1), {}),
            (crosswalk_classifier("a", "b"), NodeTimeoutError("N", 1.0, kind="run", run_timeout=1.0), {"a": "/a", "b": "/b"}),
            *[
                (get_profile(node).classifier, NodeTimeoutError(node, 1.0, kind="run", run_timeout=1.0), {"dspace_collection": "c"})
                for node in ("ValidateDspaceTarget", "DryRunImport", "ImportToDspace")
            ],
        ],
    )
    def test_classifications_fit_the_catalog(self, classify, exc, state):
        """Lo que devuelve un clasificador siempre se puede convertir en un ErrorContract."""
        result = classify(exc, state)
        build_error(result.code, "N", result.message, **result.context)


# ---------------------------------------------------------------------------
# Perfiles
# ---------------------------------------------------------------------------

class TestProfiles:

    @pytest.mark.asyncio
    async def test_every_subgraph_node_has_a_profile(self):
        """D11: el registro cubre todos los nodos de los subgrafos (reemplaza la cobertura de PHASE_OF)."""
        builds = [
            ("Ingest", build_ingest_subgraph),
            ("CrosswalkDedup", build_crosswalk_dedup_subgraph),
            ("CrosswalkDedup", build_enrichment_subgraph),  # se compila dentro de CrosswalkDedup
            ("Export", build_export_subgraph),
        ]
        for phase, build in builds:
            subgraph = await build()
            for node in subgraph.nodes:
                if node.startswith("__"):
                    continue
                # Los ErrorReview[<nodo>] toman la fase del nodo que revisan (D20)
                assert get_profile(reviewed_node(node) or node).phase == phase, node

    def test_retry_only_for_external_nodes(self):
        for node, profile in NODE_PROFILES.items():
            assert (profile.retry_policy is not None) == (profile.kind is NodeKind.EXTERNAL), node

    def test_pivot_is_never_retried(self):
        assert get_profile("ImportToDspace").retry_policy is None

    def test_subgraph_nodes_have_no_handler(self):
        """D27: el handler va solo en las hojas."""
        assert node_options("EnrichmentSubgraph") == {}

    def test_node_options(self):
        options = node_options("Deduplicate")
        assert options["error_handler"] is error_handler
        assert options["retry_policy"].retry_on is is_transient
        assert "error_handler" not in node_options("ValidateInputCSVs")

    def test_timeouts_only_on_nodes_that_classify_them(self):
        """Un `TimeoutPolicy` sin clasificador haría fallar la ejecución con `NodeTimeoutError`."""
        for node, profile in NODE_PROFILES.items():
            if profile.timeout is not None:
                assert profile.handles_errors, node
                assert node_options(node)["timeout"] is profile.timeout

    def test_agents_and_reviews_are_known_nodes(self):
        for node, profile in NODE_PROFILES.items():
            if profile.agent:
                assert profile.agent in NODE_PROFILES, node
            for target in profile.resume_points.values():
                assert target in NODE_PROFILES, node

    def test_review_names(self):
        assert review_node_name("DryRunImport") == "ErrorReview[DryRunImport]"
        assert reviewed_node("ErrorReview[DryRunImport]") == "DryRunImport"
        assert reviewed_node("DryRunImport") is None
        assert phase_of("ErrorReview[Deduplicate]") == "CrosswalkDedup"
        assert phase_of("NoExiste") == "Unknown"

    def test_unknown_node(self):
        with pytest.raises(KeyError, match="perfil"):
            get_profile("NoExiste")


class TestResolveIntent:

    def test_retry_and_terminate(self):
        assert resolve_intent("Deduplicate", RETRY) == "Deduplicate"
        assert resolve_intent("Deduplicate", TERMINATE) == END

    def test_resume_at(self):
        """D21: tras un error de DryRunImport, corregir el destino revalida desde ValidateDspaceTarget."""
        assert resolve_intent("DryRunImport", resume_at("dspace_target")) == "ValidateDspaceTarget"
        assert resolve_intent("ValidateDspaceTarget", resume_at("dspace_target")) == "ValidateDspaceTarget"

    def test_undeclared_points_fail(self):
        with pytest.raises(ValueError, match="punto de reanudación"):
            resolve_intent("Deduplicate", resume_at("dspace_target"))
        with pytest.raises(ValueError, match="CONTINUE"):
            resolve_intent("Deduplicate", CONTINUE)

    @pytest.mark.parametrize(
        ("node", "codes"),
        [
            ("Deduplicate", ["DEDUP_SERVICE_UNAVAILABLE", "DEDUP_DATA_REJECTED"]),
            ("ValidateDspaceTarget", ["DSPACE_UNAVAILABLE", "DSPACE_COLLECTION_NOT_FOUND", "DSPACE_COLLECTION_INVALID"]),
            ("DryRunImport", ["DSPACE_UNAVAILABLE"]),
            ("PDFIngest", ["MINIO_SERVICE_UNAVAILABLE", "MINIO_TIMEOUT"]),
            ("MapSourceToGeneric", ["CROSSWALK_SERVICE_UNAVAILABLE", "CROSSWALK_JOB_FAILED"]),
            ("GenerateSourceCrosswalkConfig", ["CROSSWALK_CONFIG_INVALID", "CROSSWALK_SERVICE_UNAVAILABLE"]),
            ("FinalizeSourceCrosswalkConfig", ["CROSSWALK_CONFIG_INVALID", "CROSSWALK_JOB_FAILED"]),
        ],
    )
    def test_review_options_resolve(self, node: str, codes: list[str]):
        """Toda opción que el catálogo ofrece para los codes de un nodo con revisión tiene destino."""
        for code in codes:
            for intent in ERROR_CODES[code].review.options.values():
                resolve_intent(node, intent)


# ---------------------------------------------------------------------------
# Router de escalamiento
# ---------------------------------------------------------------------------

@pytest.fixture
def dedup_with_agent(monkeypatch):
    """
    El mecanismo de N1 (`agent`, `agent_budget`, `agent_recoverable`) sigue en H4
    aunque hoy ningún nodo tenga agente: se prueba con un perfil de prueba.
    """
    import dataclasses

    import packages.bulk_import.errors.profiles as profiles

    profile = dataclasses.replace(profiles._PROFILES["Deduplicate"], agent="RecoveryAgent")
    monkeypatch.setitem(profiles._PROFILES, "Deduplicate", profile)
    return "RecoveryAgent"


@pytest.fixture
def map_source_without_review(monkeypatch):
    """Desde H6 todos los nodos externos tienen ErrorReview: el caso sin revisión se prueba con un perfil de prueba."""
    import dataclasses

    import packages.bulk_import.errors.profiles as profiles

    profile = dataclasses.replace(profiles._PROFILES["MapSourceToGeneric"], review=False)
    monkeypatch.setitem(profiles._PROFILES, "MapSourceToGeneric", profile)


def _agent_recoverable() -> ErrorContract:
    return ErrorContract(
        node="Deduplicate", code="DEDUP_DATA_REJECTED", category=ErrorCategory.AGENT_RECOVERABLE, message="x",
    )


class TestEscalationTarget:

    def test_data_rejection_goes_straight_to_review(self):
        """Sin agente, un CSV rechazado va a la revisión humana."""
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "x")
        assert err.category is ErrorCategory.HUMAN_RECOVERABLE
        assert escalation_target(err, {}) == "ErrorReview[Deduplicate]"

    def test_agent_first(self, dedup_with_agent):
        assert escalation_target(_agent_recoverable(), {}) == dedup_with_agent

    def test_agent_budget_exhausted_goes_to_review(self, dedup_with_agent):
        state = {"recovery_attempts": {"Deduplicate": 1}}
        assert escalation_target(_agent_recoverable(), state) == "ErrorReview[Deduplicate]"

    def test_human_recoverable_goes_to_review(self):
        err = build_error("DSPACE_COLLECTION_NOT_FOUND", "ValidateDspaceTarget", "x", collection="c")
        assert escalation_target(err, {}) == "ErrorReview[ValidateDspaceTarget]"

    def test_exhausted_transient_goes_to_review(self):
        err = escalate(
            build_error("DEDUP_SERVICE_UNAVAILABLE", "Deduplicate", "x"),
            ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted",
        )
        assert escalation_target(err, {}) == "ErrorReview[Deduplicate]"

    def test_no_review_leaves_error_open(self, map_source_without_review):
        """Sin revisión, el error queda abierto: END del subgrafo y el gate lo cierra como unresolved."""
        err = escalate(
            build_error("CROSSWALK_SERVICE_UNAVAILABLE", "MapSourceToGeneric", "x", input_path="a", config_path="b"),
            ErrorCategory.HUMAN_RECOVERABLE, by="error_handler", reason="retries_exhausted",
        )
        assert escalation_target(err, {}) == END

    def test_terminal_goes_to_end(self):
        err = build_error("DRY_RUN_FAILED", "DryRunImport", "x", collection="c")
        assert escalation_target(err, {}) == END


class TestErrorRouter:

    def test_routes(self):
        route = make_error_router("Deduplicate", "MetadataReconciliation")
        err = build_error("DEDUP_DATA_REJECTED", "Deduplicate", "x")
        assert route({}) == "MetadataReconciliation"
        assert route({"node_errors": {"Deduplicate": err}}) == "ErrorReview[Deduplicate]"
        assert route({"node_errors": {"OtroNodo": err}}) == "MetadataReconciliation"  # solo lee su clave (D5)
        assert route({"termination": {"kind": "fatal"}}) == END

    def test_destinations(self):
        assert error_destinations("Deduplicate", "MetadataReconciliation") == [
            "MetadataReconciliation", "ErrorReview[Deduplicate]", END,
        ]
        assert error_destinations("ValidateInputCSVs", "X") == ["X", END]


# ---------------------------------------------------------------------------
# error_handler en un grafo compilado
# ---------------------------------------------------------------------------

class _HandlerState(TypedDict, total=False):
    node_errors: Annotated[dict[str, ErrorContract], merge_node_errors]
    termination: dict
    recovery_attempts: dict[str, int]
    dedup_output_csv_path: str
    source_csv_path: str
    source_crosswalk_config: str
    calls: Annotated[list[str], operator.add]


_FAST_RETRY = RetryPolicy(max_attempts=3, initial_interval=0.001, jitter=False, retry_on=is_transient)


def _failing(name: str, errors: list[Optional[BaseException]]):
    """Nodo que lanza, en orden, cada excepción de `errors` (None = éxito)."""
    pending = list(errors)

    def node(state: _HandlerState) -> dict[str, Any]:
        exc = pending.pop(0) if pending else None
        if exc is not None:
            raise exc
        return {"calls": [name]}

    return node


def _recorder(name: str):
    return lambda state: {"calls": [name]}


def _graph(node: str, errors: list[Optional[BaseException]]):
    """START → node → Next → END, con el agente y la revisión de `node` como nodos que solo registran."""
    builder = StateGraph(_HandlerState)
    builder.add_node(node, _failing(node, errors), retry_policy=_FAST_RETRY, error_handler=error_handler)
    builder.add_node("Next", _recorder("Next"))
    profile = get_profile(node)
    if profile.agent:
        builder.add_node(profile.agent, _recorder(profile.agent))
        builder.add_edge(profile.agent, END)
    if profile.review:
        builder.add_node(review_node_name(node), _recorder(review_node_name(node)))
        builder.add_edge(review_node_name(node), END)
    builder.add_edge(START, node)
    builder.add_conditional_edges(node, make_error_router(node, "Next"), error_destinations(node, "Next"))
    builder.add_edge("Next", END)
    return builder.compile(checkpointer=InMemorySaver())


def _run(graph, state: Optional[dict] = None) -> dict:
    config = {"configurable": {"thread_id": "t"}}
    graph.invoke({"calls": [], **(state or {})}, config)
    return graph.get_state(config).values


class TestErrorHandler:

    def test_transient_resolved_by_retry(self):
        values = _run(_graph("Deduplicate", [ServiceUnavailable("deduplicator", "down"), None]))
        assert values["calls"] == ["Deduplicate", "Next"]
        assert values.get("node_errors", {}) == {}

    def test_transient_exhausted_goes_to_review(self):
        """D30: tras agotar los reintentos, el error pasa a human_recoverable y va a ErrorReview."""
        down = [ServiceUnavailable("deduplicator", "down")] * 3
        values = _run(_graph("Deduplicate", down))
        assert values["calls"] == ["ErrorReview[Deduplicate]"]
        err = values["node_errors"]["Deduplicate"]
        assert err.code == "DEDUP_SERVICE_UNAVAILABLE"
        assert err.category is ErrorCategory.HUMAN_RECOVERABLE
        assert err.escalations[0].reason == "retries_exhausted"

    def test_data_error_is_not_retried_and_goes_to_review(self):
        detail = '{"error": "En csv_file2 (fila 3): el campo obligatorio \'title\' no puede estar vacío."}'
        node = _failing("Deduplicate", [_service_response("deduplicator", 400, detail), None])
        calls: list[str] = []

        def counted(state):
            calls.append("Deduplicate")
            return node(state)

        builder = StateGraph(_HandlerState)
        builder.add_node("Deduplicate", counted, retry_policy=_FAST_RETRY, error_handler=error_handler)
        builder.add_node("ErrorReview[Deduplicate]", _recorder("ErrorReview[Deduplicate]"))
        builder.add_edge(START, "Deduplicate")
        builder.add_conditional_edges(
            "Deduplicate", make_error_router("Deduplicate", END), error_destinations("Deduplicate", END),
        )
        builder.add_edge("ErrorReview[Deduplicate]", END)
        values = _run(builder.compile(checkpointer=InMemorySaver()), {"dedup_output_csv_path": "/r/o.csv"})

        assert calls == ["Deduplicate"]  # sin reintentos del nivel 0
        assert values["calls"] == ["ErrorReview[Deduplicate]"]
        err = values["node_errors"]["Deduplicate"]
        assert (err.code, err.category) == ("DEDUP_DATA_REJECTED", ErrorCategory.HUMAN_RECOVERABLE)
        assert (err.context["file"], err.context["row"], err.context["field"]) == ("csv_file2", 3, "title")

    def test_job_failure_goes_to_review(self):
        values = _run(_graph("Deduplicate", [ServiceFailed("deduplicator", "La deduplicación 3 fue cancelada.", job_id=3)]))
        assert values["calls"] == ["ErrorReview[Deduplicate]"]
        assert values["node_errors"]["Deduplicate"].code == "DEDUP_JOB_FAILED"

    def test_auth_rejection_is_fatal(self):
        values = _run(_graph("Deduplicate", [_service_response("deduplicator", 401)]))
        assert values["calls"] == []
        assert (values["termination"]["kind"], values["termination"]["code"]) == ("fatal", "DEDUP_AUTH_REJECTED")

    def test_exhausted_without_review_stays_open(self, map_source_without_review):
        """Sin ErrorReview, el error queda abierto y el subgrafo termina (el gate lo cierra)."""
        values = _run(
            _graph("MapSourceToGeneric", [ServiceUnavailable("crosswalk", "down")] * 3),
            {"source_csv_path": "/in.csv", "source_crosswalk_config": "/cfg.json"},
        )
        assert values["calls"] == []
        assert values["node_errors"]["MapSourceToGeneric"].code == "CROSSWALK_SERVICE_UNAVAILABLE"

    def test_fatal_goes_to_termination(self):
        values = _run(
            _graph("MapSourceToGeneric", [_service_response("crosswalk", 400, "rechazado")]),
            {"source_csv_path": "/in.csv", "source_crosswalk_config": "/cfg.json"},
        )
        assert values["calls"] == []
        assert values.get("node_errors", {}) == {}
        termination = values["termination"]
        assert (termination["kind"], termination["code"], termination["phase"]) == (
            "fatal", "CROSSWALK_REQUEST_INVALID", "CrosswalkDedup",
        )
        assert termination["cause"].context["http_status"] == 400

    def test_unexpected_exception_propagates(self):
        """D7: lo que el clasificador no reconoce no recibe code y hace fallar la ejecución."""
        graph = _graph("Deduplicate", [KeyError("columna")])
        with pytest.raises(KeyError, match="columna"):
            graph.invoke({"calls": []}, {"configurable": {"thread_id": "t"}})
