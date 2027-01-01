"""
Tests de la traducción excepción de `packages.clients` → code del catálogo (spec 017, D4–D6).

Dos guardas y el comportamiento de los clasificadores:
  - toda excepción pública de `packages.clients` y `packages.transforms` tiene code en al menos
    una tabla de `service_codes.py`, y todos los codes de las tablas existen en el catálogo;
  - el `context` que arma cada clasificador con una excepción de la jerarquía es válido para el
    modelo del code (si no, `build_error` fallaría en el `error_handler`);
  - la búsqueda sigue la jerarquía y respeta el servicio de la excepción.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest
from langgraph.errors import NodeTimeoutError

import packages.clients
import packages.transforms
from packages.bulk_import.errors.catalog import ERROR_CODES
from packages.bulk_import.errors.classifiers import (
    classify_artifact,
    classify_deduplicate,
    classify_enrichment,
    classify_pdf_ingest,
    classify_saf,
    crosswalk_classifier,
)
from packages.bulk_import.errors.intent import CONTINUE
from packages.bulk_import.errors.profiles import get_profile
from packages.bulk_import.errors.report import build_error
from packages.bulk_import.errors.service_codes import (
    DSPACE_DRY_RUN_CODES,
    DSPACE_TARGET_CODES,
    SERVICE_CODES,
    TRANSFORM_CODES,
    service_code,
)
from packages.clients.errors import (
    AuthRejected,
    DataRejected,
    RequestRejected,
    ResourceNotFound,
    ServiceError,
    ServiceTimeout,
    ServiceUnavailable,
)
from packages.transforms.errors import CsvReadError, SafGenerationError

# Bases que no se lanzan directo: no necesitan code propio
_ABSTRACT_ERRORS: frozenset[type[BaseException]] = frozenset({ServiceError})


def _public_exceptions() -> list[type[BaseException]]:
    """Excepciones públicas definidas en los módulos de `packages.clients` y `packages.transforms`."""
    found: set[type[BaseException]] = set()
    for package in (packages.clients, packages.transforms):
        modules = [package] + [
            importlib.import_module(info.name)
            for info in pkgutil.walk_packages(package.__path__, prefix=f"{package.__name__}.")
        ]
        for module in modules:
            for name, obj in vars(module).items():
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, BaseException)
                    and obj.__module__ == module.__name__
                    and not name.startswith("_")
                ):
                    found.add(obj)
    return sorted(found - _ABSTRACT_ERRORS, key=lambda cls: f"{cls.__module__}.{cls.__qualname__}")


_SERVICE_CASES = [
    (service, exc_class, code)
    for service, codes in SERVICE_CODES.items()
    for exc_class, code in codes.items()
]


class TestCatalogCoverage:

    def test_hierarchy_is_found(self):
        """El recorrido de los paquetes encuentra la jerarquía (si no, el test siguiente no prueba nada)."""
        assert ServiceUnavailable in _public_exceptions()

    @pytest.mark.parametrize("exc_class", _public_exceptions(), ids=lambda cls: cls.__qualname__)
    def test_every_public_exception_has_a_code(self, exc_class: type[BaseException]):
        mapped = {cls for codes in (*SERVICE_CODES.values(), TRANSFORM_CODES) for cls in codes}
        assert exc_class in mapped, (
            f"{exc_class.__module__}.{exc_class.__qualname__} no tiene code en ninguna tabla de "
            "packages/bulk_import/errors/service_codes.py"
        )

    @pytest.mark.parametrize("service, exc_class, code", _SERVICE_CASES)
    def test_every_table_code_is_in_the_catalog(self, service, exc_class, code):
        assert code in ERROR_CODES, f"La tabla de '{service}' usa el code '{code}', que no está en el catálogo"

    @pytest.mark.parametrize("code", TRANSFORM_CODES.values())
    def test_every_transform_code_is_in_the_catalog(self, code: str):
        assert code in ERROR_CODES

    def test_tables_are_read_only(self):
        with pytest.raises(TypeError):
            SERVICE_CODES["crosswalk"][ServiceError] = "X"  # type: ignore[index]


class TestServiceCode:

    def test_subclass_without_entry_uses_its_base(self):
        assert service_code(ServiceTimeout("crosswalk", "timeout"), ("crosswalk",)) == "CROSSWALK_SERVICE_UNAVAILABLE"

    def test_subclass_with_entry_wins(self):
        assert service_code(ServiceTimeout("minio", "timeout"), ("minio",)) == "MINIO_TIMEOUT"

    def test_service_not_used_by_the_node(self):
        assert service_code(ServiceUnavailable("minio", "caído"), ("crosswalk",)) is None

    def test_exception_without_code_in_its_service(self):
        """El extractor solo tiene code para credenciales: lo demás lo resuelve el clasificador del nodo."""
        assert service_code(RequestRejected("metadata_extractor", "400"), ("metadata_extractor",)) is None

    def test_base_class_has_no_code(self):
        assert service_code(ServiceError("crosswalk", "falla"), ("crosswalk",)) is None

    def test_other_exceptions(self):
        assert service_code(ValueError("bug"), ("crosswalk",)) is None


def _classify(service: str, exc: ServiceError):
    """Clasifica `exc` con el clasificador del nodo que usa `service`."""
    if service == "crosswalk":
        return crosswalk_classifier("input", "config")(exc, {"input": "/r/in.csv", "config": "/r/cfg.json"})
    if service == "deduplicator":
        return classify_deduplicate(exc, {"dedup_output_csv_path": "/r/out.csv"})
    if service == "aira":
        return classify_enrichment(exc, {"generic_source_csv_path": "/r/generic.csv"})
    return classify_pdf_ingest(exc, {"minio_bucket": "sedici", "minio_prefix": "lote/"})


class TestSafClassifier:
    """`GenerateSafToImport` traduce solo la falla prevista de `packages.transforms` (spec 021, D7)."""

    _STATE = {"sedici_ready_csv_path": "/r/sedici.csv", "saf_output_path": "/r/saf"}

    def test_saf_error_has_its_code_and_a_valid_context(self):
        result = classify_saf(SafGenerationError("item_002: no existe el adjunto 'a.pdf'."), self._STATE)
        assert result is not None and result.code == "SAF_GENERATION_FAILED"
        assert result.message == "item_002: no existe el adjunto 'a.pdf'."
        contract = build_error(result.code, "GenerateSafToImport", result.message, **result.context)
        assert (contract.context["csv_path"], contract.context["saf_path"]) == ("/r/sedici.csv", "/r/saf")

    def test_detail_keeps_the_original_error(self):
        exc = SafGenerationError("No se pudo escribir.")
        exc.__cause__ = OSError(28, "No space left on device")
        assert "No space left" in classify_saf(exc, self._STATE).context["detail"]

    @pytest.mark.parametrize("exc", [ValueError("bug"), OSError("disco"), ServiceUnavailable("dspace", "caído")])
    def test_other_exceptions_are_not_recognized(self, exc: Exception):
        assert classify_saf(exc, self._STATE) is None

    def test_node_profile_uses_it(self):
        assert get_profile("GenerateSafToImport").classifier is classify_saf


def test_csv_read_error_is_an_unreadable_artifact():
    """`MetadataCorrections` lee el CSV con `packages.transforms` (spec 021, D9)."""
    result = classify_artifact(CsvReadError("/r/a.csv", "No existe el CSV '/r/a.csv'."), {})
    assert result is not None and result.code == "CSV_UNREADABLE"
    assert build_error(result.code, "MetadataCorrections", result.message, **result.context).context["path"] == "/r/a.csv"


class TestClassifiers:

    @pytest.mark.parametrize("service, exc_class, code", _SERVICE_CASES)
    def test_classifier_gives_the_table_code_with_a_valid_context(self, service, exc_class, code):
        exc = exc_class(service, f"Falla de {service}", http_status=503, job_id=4, detail="detalle del servicio")
        result = _classify(service, exc)
        assert result is not None and result.code == code
        assert result.message == str(exc)
        # El `error_handler` arma el contrato con `build_error`: el `context` tiene que respetar el modelo
        build_error(result.code, "Nodo", result.message, **result.context)

    def test_crosswalk_context_keeps_paths_and_service_attrs(self):
        exc = ServiceUnavailable("crosswalk", "caído", http_status=503, job_id=4, detail="Bad gateway")
        context = _classify("crosswalk", exc).context
        assert context == {
            "input_path": "/r/in.csv", "config_path": "/r/cfg.json",
            "http_status": 503, "job_id": 4, "detail": "Bad gateway",
        }

    def test_minio_context_has_no_service_attrs(self):
        """`MinioContext` no tiene `http_status` ni `job_id`: el clasificador no los agrega."""
        context = _classify("minio", ResourceNotFound("minio", "No existe el bucket", http_status=404)).context
        assert context == {"bucket": "sedici", "prefix": "lote/", "detail": "No existe el bucket"}

    @pytest.mark.parametrize("exc_class", [AuthRejected, ServiceUnavailable, ServiceTimeout])
    def test_exception_of_another_service_is_not_recognized(self, exc_class):
        """
        Un `ServiceError` ajeno da None, así `first_match` prueba el siguiente clasificador. Las
        transitorias no pueden caer en la regla de `is_transient` del nodo (servicio caído).
        """
        assert classify_deduplicate(exc_class("crosswalk", "falla"), {}) is None
        assert crosswalk_classifier("a", "b")(exc_class("deduplicator", "falla"), {}) is None
        assert classify_pdf_ingest(exc_class("crosswalk", "falla"), {}) is None
        assert classify_enrichment(exc_class("crosswalk", "falla"), {}) is None

    def test_enrichment_context_and_node_timeout(self):
        """AIRA no tiene jobs: el `context` no lleva `job_id`. El timeout del nodo cuenta como servicio caído."""
        exc = ServiceUnavailable("aira", "caída", http_status=503, detail="Bad gateway")
        assert _classify("aira", exc).context == {
            "path": "/r/generic.csv", "http_status": 503, "detail": "Bad gateway",
        }
        timeout = NodeTimeoutError("EnrichMetadata", 360.0, kind="idle", idle_timeout=360.0)
        result = _classify("aira", timeout)
        assert result.code == "ENRICHMENT_SERVICE_UNAVAILABLE"
        build_error(result.code, "EnrichMetadata", result.message, **result.context)

    @pytest.mark.parametrize("code, options", [
        ("ENRICHMENT_SERVICE_UNAVAILABLE", ["retry_later", "continue_without_aira", "abort"]),
        ("ENRICHMENT_SERVICE_FAILED", ["retry_later", "continue_without_aira", "abort"]),
        ("ENRICHMENT_CONTRACT_ERROR", ["continue_without_aira", "abort"]),
        ("ENRICHMENT_NOT_CONFIGURED", ["continue_without_aira", "abort"]),
    ])
    def test_every_enrichment_failure_allows_importing_without_aira(self, code, options):
        """Solo se ofrece reintentar cuando esperar puede resolverlo (spec 019, D5)."""
        review = ERROR_CODES[code].review
        assert list(review.options) == options
        assert review.options["continue_without_aira"] == CONTINUE

    def test_exception_without_code_in_its_service_is_not_recognized(self):
        """El extractor solo tiene code para credenciales: un 400 suyo no se reconoce en el nodo."""
        assert classify_pdf_ingest(RequestRejected("metadata_extractor", "400"), {}) is None


def test_dedup_data_rejection_brings_the_signaled_row():
    """El `context` de `DEDUP_DATA_REJECTED` lleva lo que señaló el backend: lo usa el presentador de la revisión."""
    exc = DataRejected(
        "deduplicator", "El deduplicador rechazó csv_file2", http_status=400,
        file="csv_file2", row=4, field="author", backend_message="En csv_file2 (fila 4) ...",
    )
    result = classify_deduplicate(exc, {"dedup_output_csv_path": "/r/out.csv"})
    assert result.code == "DEDUP_DATA_REJECTED"
    assert {key: result.context[key] for key in ("file", "row", "field")} == {"file": "csv_file2", "row": 4, "field": "author"}
    build_error(result.code, "Deduplicate", result.message, **result.context)


# ─── DSpace: el code depende del nodo (spec 020, D3) ──────────────────────────


@pytest.mark.parametrize(
    "node, exc_class, code",
    [
        (node, exc_class, code)
        for node, codes in (("ValidateDspaceTarget", DSPACE_TARGET_CODES), ("DryRunImport", DSPACE_DRY_RUN_CODES))
        for exc_class, code in codes.items()
    ],
)
def test_dspace_node_gives_its_table_code_with_a_valid_context(node, exc_class, code):
    exc = exc_class("dspace", "Falla de DSpace", http_status=503, detail="detalle")
    result = get_profile(node).classifier(exc, {"dspace_collection": "c"})
    assert (result.code, result.message) == (code, "Falla de DSpace")
    assert (result.context["collection"], result.context["detail"]) == ("c", "detalle")
    build_error(result.code, node, result.message, **result.context)


@pytest.mark.parametrize("node", ["ValidateDspaceTarget", "DryRunImport", "ImportToDspace"])
def test_dspace_nodes_do_not_recognize_other_services(node):
    assert get_profile(node).classifier(ServiceUnavailable("minio", "caído"), {"dspace_collection": "c"}) is None
