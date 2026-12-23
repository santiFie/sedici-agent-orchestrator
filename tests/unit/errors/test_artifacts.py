"""
Tests de los artefactos internos ilegibles (`ArtifactReadError`, `classify_artifact`).

Un config o un CSV intermedio que no se puede leer es una invariante rota: el
pipeline termina con una finalización fatal (`CONFIG_UNREADABLE`, `CSV_UNREADABLE`)
en lugar de seguir con un mapeo o una lista vacíos.
"""

from __future__ import annotations

import json

import pandas as pd
import pytest
from langgraph.errors import NodeError

from packages.bulk_import.errors.artifacts import ArtifactReadError
from packages.bulk_import.errors.classifiers import classify_artifact
from packages.bulk_import.errors.handler import error_handler


# ---------------------------------------------------------------------------
# Clasificador y error_handler
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("kind", "code"), [("config", "CONFIG_UNREADABLE"), ("csv", "CSV_UNREADABLE")])
def test_classify_artifact_maps_kind_to_code(kind, code):
    exc = ArtifactReadError("/ws/x", kind, "el archivo no existe")
    classification = classify_artifact(exc, {})
    assert (classification.code, classification.context) == (code, {"path": "/ws/x", "detail": "el archivo no existe"})


def test_classify_artifact_ignores_other_exceptions():
    """Solo reconoce `ArtifactReadError`: un bug sigue siendo nivel 3."""
    assert classify_artifact(KeyError("x"), {}) is None


@pytest.mark.parametrize("node", ["MetadataReconciliation", "MapSourceToGeneric", "GenerateSediciTargetConfig", "CurateMetadata"])
def test_unreadable_artifact_ends_the_phase_as_fatal(node):
    """El error_handler del nodo lo convierte en una finalización fatal registrada, no en una excepción suelta."""
    exc = ArtifactReadError("/ws/cfg.json", "config", "no se pudo leer el JSON")
    command = error_handler({}, NodeError(node=node, error=exc))

    termination = command.update["termination"]
    assert (termination["kind"], termination["code"], termination["node"]) == ("fatal", "CONFIG_UNREADABLE", node)


# ---------------------------------------------------------------------------
# Helpers que ya no devuelven vacío
# ---------------------------------------------------------------------------

def test_read_crosswalk_config_without_config_is_empty():
    """Sin config (crosswalk de la fuente salteado) no es un error."""
    from packages.bulk_import.nodes.crosswalk_base.helpers import read_crosswalk_config

    assert read_crosswalk_config(None) == ([], {})


@pytest.mark.parametrize("content", [None, "{no es json", '{"a": 1}'])
def test_read_crosswalk_config_raises_on_unusable_file(tmp_path, content):
    from packages.bulk_import.nodes.crosswalk_base.helpers import read_crosswalk_config

    cfg = tmp_path / "cfg.json"
    if content is not None:
        cfg.write_text(content, encoding="utf-8")
    with pytest.raises(ArtifactReadError) as exc_info:
        read_crosswalk_config(str(cfg))
    assert exc_info.value.kind == "config"


def test_load_crosswalk_mappings_raises_on_corrupt_config(tmp_path):
    from packages.bulk_import.nodes.reconciliation_node import load_crosswalk_mappings

    cfg = tmp_path / "cfg.json"
    cfg.write_text("[[{", encoding="utf-8")
    with pytest.raises(ArtifactReadError):
        load_crosswalk_mappings(str(cfg))


def test_csv_handler_read_raises_instead_of_returning_empty(tmp_path):
    """Antes devolvía [] y CurateMetadata seguía sin curar nada y sin avisar."""
    from packages.bulk_import.nodes.curation_nodes import CsvHandler

    with pytest.raises(ArtifactReadError) as exc_info:
        CsvHandler.read(str(tmp_path / "no_existe.csv"))
    assert exc_info.value.kind == "csv"


def test_read_csv_head_raises_on_unreadable_csv(tmp_path):
    from packages.bulk_import.nodes.source_to_generic.helpers import _read_csv_head

    bad = tmp_path / "latin1.csv"
    bad.write_bytes("título\nPérez\n".encode("latin-1"))
    with pytest.raises(ArtifactReadError):
        _read_csv_head(str(bad))


def test_remnant_samples_never_send_an_error_text_to_the_prompt(tmp_path):
    from packages.bulk_import.nodes.target_crosswalk_agent.helpers import read_remnant_samples

    with pytest.raises(ArtifactReadError):
        read_remnant_samples(str(tmp_path / "no_existe.csv"), ["Interno"])
    assert read_remnant_samples(str(tmp_path / "no_existe.csv"), []) == "No hay columnas remanentes."


def test_missing_target_prompt_raises(monkeypatch):
    """Sin prompt no hay agente: no se usa un prompt de respaldo escrito en el código."""
    from packages.bulk_import.nodes.target_crosswalk_agent import node as target_node

    def _missing(*args, **kwargs):
        raise FileNotFoundError("agent_prompts/target_sedici_agent.md")

    monkeypatch.setattr(target_node, "load_agent_prompt", _missing)
    monkeypatch.setattr(target_node, "read_remnant_samples", lambda *a, **k: "muestras")
    monkeypatch.setattr(target_node, "format_sedici_catalog_for_prompt", lambda catalog: "catálogo")

    with pytest.raises(FileNotFoundError):
        target_node.TargetSediciCrosswalkGenerator().build_prompt({"csv_path": "x.csv", "catalog": []}, ["Interno"])


# ---------------------------------------------------------------------------
# custom_regexes.json (bug: un catálogo corrupto se sobrescribía)
# ---------------------------------------------------------------------------

@pytest.fixture
def regex_catalog(tmp_path, monkeypatch):
    from packages.bulk_import.nodes.source_to_generic import helpers

    path = tmp_path / "custom_regexes.json"
    monkeypatch.setattr(helpers, "CUSTOM_REGEX_FILE", path)
    return path


@pytest.mark.parametrize("content", ["{no es json", '{"pattern": "x"}', '[{"pattern": "("}]'])
def test_corrupt_regex_catalog_is_never_overwritten(regex_catalog, content):
    from packages.bulk_import.nodes.source_to_generic.helpers import get_all_regex_strategies, save_custom_regex

    regex_catalog.write_text(content, encoding="utf-8")

    with pytest.raises(ArtifactReadError):
        get_all_regex_strategies()
    with pytest.raises(ArtifactReadError):
        save_custom_regex(r"\s*;\s*")

    assert regex_catalog.read_text(encoding="utf-8") == content


def test_save_custom_regex_appends_and_leaves_no_temp_files(regex_catalog):
    from packages.bulk_import.nodes.source_to_generic.helpers import is_known_regex, save_custom_regex

    regex_catalog.write_text(json.dumps([{"pattern": "a+"}]), encoding="utf-8")
    save_custom_regex("b+")

    assert json.loads(regex_catalog.read_text(encoding="utf-8")) == [{"pattern": "a+"}, {"pattern": "b+"}]
    assert is_known_regex("b+")
    assert [p.name for p in regex_catalog.parent.iterdir()] == ["custom_regexes.json"]


def test_missing_regex_catalog_is_created(regex_catalog):
    from packages.bulk_import.nodes.source_to_generic.helpers import save_custom_regex

    save_custom_regex("c+")
    assert json.loads(regex_catalog.read_text(encoding="utf-8")) == [{"pattern": "c+"}]


# ---------------------------------------------------------------------------
# Propagación del enriquecimiento (D-C: nivel 3 + invariantes explícitas)
# ---------------------------------------------------------------------------

def test_propagation_rejects_duplicated_ids():
    from packages.bulk_import.nodes.reconciliation_node import MetadataReconciler

    reconciled = pd.DataFrame({"id": ["1"], "doi": [""]})
    generic = pd.DataFrame({"id": ["1", "1"], "doi": ["10.1/a", "10.1/b"]})
    with pytest.raises(ValueError, match="ids repetidos"):
        MetadataReconciler(umbral_seguro=10).propagate_enrichment(reconciled, generic)


def test_propagation_rejects_generic_without_id():
    from packages.bulk_import.nodes.reconciliation_node import MetadataReconciler

    reconciled = pd.DataFrame({"id": ["1"], "doi": [""]})
    with pytest.raises(ValueError, match="columna 'id'"):
        MetadataReconciler(umbral_seguro=10).propagate_enrichment(reconciled, pd.DataFrame({"doi": ["x"]}))


@pytest.mark.parametrize("path", [None, "no_existe.csv"])
def test_enabled_enrichment_requires_the_generic_csv(tmp_path, path):
    """Con el enriquecimiento habilitado, un genérico ausente ya no se saltea en silencio."""
    from packages.bulk_import.nodes.reconciliation_node import _read_generic_csv

    with pytest.raises(ArtifactReadError) as exc_info:
        _read_generic_csv(str(tmp_path / path) if path else None)
    assert exc_info.value.kind == "csv"
