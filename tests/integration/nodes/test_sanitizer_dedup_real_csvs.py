"""
Tests de integración del `PreDedupSanitizer` contra el Deduplicador real (backend `develop`).

Cada fuente real de `tests/data/crosswalk_dedup/` pasa por el crosswalk real
(fuente → genérico), el sanitizer y el Deduplicador. Verifican la garantía
central del plan de manejo de errores del Deduplicador: **el backend nunca
responde `400`**. Cada fuente termina de una de dos formas:

- `FINISHED`, con las correcciones verdaderas aplicadas y las filas sin datos
  obligatorios en `pending_to_review.csv`;
- un error fatal claro del sanitizer (esquema incompleto), sin llamar al
  Deduplicador.

Requieren el backend de Crosswalk/Deduplicador (`make up`). Si no responde, se saltean.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import socket
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import pytest

from packages.bulk_import.clients.crosswalk_client import CrosswalkClient
from packages.bulk_import.clients.deduplicator_client import DeduplicatorClient
from packages.bulk_import.nodes.dedup_input_rules import validate_file
from packages.bulk_import.nodes.reconciliation_node import metadata_reconciliation
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer
from packages.bulk_import.utils.config import config

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA = PROJECT_ROOT / "tests" / "data" / "crosswalk_dedup"
CONFIGS = DATA / "configs"
SEDICI_INPUT = DATA / "repository" / "sedici_input.csv"
SEDICI_TO_GENERIC_CONFIG = PROJECT_ROOT / "packages" / "bulk_import" / "scripts" / "crosswalk" / "configs" / "export_10915_crosswalkconfig.json"


def _reachable(url: str) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 80), timeout=2):
            return True
    except OSError:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _reachable(config.CROSSWALK_API_URL), reason="El backend de Crosswalk/Deduplicador no está levantado",
    ),
]

# nombre: (CSV de origen, config de crosswalk fuente → genérico)
SOURCES_THAT_REACH_THE_DEDUPLICATOR = {
    "doaj": (DATA / "raw" / "Doaj.csv", DATA / "raw" / "crosswalk_config_unlp_doaj.json"),
    "springer_rules": (DATA / "raw" / "SearchResults.csv", CONFIGS / "crosswalk_config_springer_rules.json"),
    "pubmed": (DATA / "raw" / "Pubmed.csv", CONFIGS / "crosswalk_config_pubmed.json"),
    "memoria": (DATA / "raw" / "Memoria.csv", CONFIGS / "crosswalk_config_memoria.json"),
    "oaidc": (DATA / "dedup_benchmarks" / "oaidc_input.csv", CONFIGS / "crosswalk_config_oaidc.json"),
    "romero": (DATA / "dedup_benchmarks" / "result-14531-Romero.csv", CONFIGS / "crosswalk_config_romero.json"),
}

# nombre: (CSV, config, reason, columnas que informa el error)
SOURCES_WITH_AN_INCOMPLETE_SCHEMA = {
    # El config del repo no mapea `Content Type`: ninguna fila tiene tipo inferible
    "springer_repo": (
        DATA / "raw" / "SearchResults.csv", CONFIGS / "crosswalk_config_springer.json", "column_unusable", ["type"],
    ),
    # Sin `Citation` no hay evidencia para inferir el tipo
    "pubmed_sin_citation": (
        DATA / "raw" / "Pubmed_sin_citation.csv", CONFIGS / "crosswalk_config_pubmed_sin_citation.json",
        "column_unusable", ["type"],
    ),
    # El export de Unpaywall no trae título ni autores
    "unpaywall": (
        DATA / "raw" / "Unpaywall.csv", CONFIGS / "crosswalk_config_unpaywall.json",
        "missing_columns", ["title", "author"],
    ),
}


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


async def _crosswalk(csv_path: Path, config_path: Path, output: Path) -> None:
    async with CrosswalkClient(poll_interval=0.5, poll_timeout=300) as client:
        output.write_bytes(await client.run_crosswalk(str(csv_path), str(config_path)))


async def _deduplicate(state: dict, name: str) -> bytes:
    async with DeduplicatorClient(poll_interval=0.5, poll_timeout=600) as client:
        return await client.detect_duplicates(state["dedup_sedici_csv_path"], state["dedup_source_csv_path"], name)


@pytest.fixture(scope="module")
def generic_sedici(tmp_path_factory) -> Path:
    """`sedici_input.csv` en formato genérico: el `csv_file1` real que el backend rechazaba sin sanear."""
    path = tmp_path_factory.mktemp("sedici") / "generic_sedici.csv"
    asyncio.run(_crosswalk(SEDICI_INPUT, SEDICI_TO_GENERIC_CONFIG, path))
    return path


def _state(workspace: Path, source_csv: Path, generic_sedici: Path) -> dict:
    shutil.copy(generic_sedici, workspace / "generic_sedici.csv")
    return {
        "source_name": workspace.name,
        "workspace_dir": str(workspace),
        "source_csv_path": str(source_csv),
        "generic_source_csv_path": str(workspace / "generic_source.csv"),
        "generic_sedici_csv_path": str(workspace / "generic_sedici.csv"),
        "pending_to_review_csv_path": str(workspace / "pending_to_review.csv"),
        "sanitized_source_csv_path": str(workspace / "sanitized_source.csv"),
        "dedup_source_csv_path": str(workspace / "dedup_source.csv"),
        "dedup_sedici_csv_path": str(workspace / "dedup_sedici.csv"),
    }


def _source_csv(name: str, csv_path: Path, workspace: Path) -> Path:
    """El CSV de Memoria viene separado por `|`: se pasa a `,` como lo haría la ingesta."""
    if name != "memoria":
        return csv_path
    converted = workspace / "memoria.csv"
    pd.read_csv(csv_path, sep="|", dtype=str, keep_default_na=False).to_csv(converted, index=False)
    return converted


def _read(path: str) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


# ---------------------------------------------------------------------------
# Fuentes reales
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", list(SOURCES_THAT_REACH_THE_DEDUPLICATOR))
def test_real_source_reaches_the_deduplicator_without_a_400(name, tmp_path, generic_sedici):
    csv_path, config_path = SOURCES_THAT_REACH_THE_DEDUPLICATOR[name]
    source_csv = _source_csv(name, csv_path, tmp_path)
    original_hash = _sha(source_csv)
    state = _state(tmp_path, source_csv, generic_sedici)
    asyncio.run(_crosswalk(source_csv, config_path, Path(state["generic_source_csv_path"])))

    updates = pre_dedup_sanitizer(state)

    assert "termination" not in updates and not updates.get("node_errors")
    # Las dos copias pasan la réplica de la validación del backend
    assert validate_file(updates["dedup_source_csv_path"]) == []
    assert validate_file(updates["dedup_sedici_csv_path"]) == []
    # El Deduplicador real las acepta: ningún 400
    result = asyncio.run(_deduplicate({**state, **updates}, name))
    assert result.decode("utf-8").startswith("id_document1,id_document2")

    # Sin metadatos inventados ni fuente pisada
    assert _sha(source_csv) == original_hash
    sanitized = _read(updates["sanitized_source_csv_path"])
    assert not sanitized.isin(["Desconocido"]).any().any()
    for correction in updates["applied_corrections"]:
        assert correction["row_id"] not in ("", "nan")
        assert correction["column"] in ("date", "type")


def test_pubmed_inferred_type_reaches_the_reconciled_csv(tmp_path, generic_sedici):
    """PubMed no trae el tipo: el que infiere el sanitizer tiene que llegar a SEDICI (Hallazgo 1 de H6)."""
    csv_path, config_path = SOURCES_THAT_REACH_THE_DEDUPLICATOR["pubmed"]
    state = {
        **_state(tmp_path, csv_path, generic_sedici),
        "source_crosswalk_config": str(config_path),
        "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
        "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
        "enrichment_enabled": False,
    }
    asyncio.run(_crosswalk(csv_path, config_path, Path(state["generic_source_csv_path"])))
    state.update(pre_dedup_sanitizer(state))
    assert any(correction["column"] == "type" for correction in state["applied_corrections"])
    Path(state["dedup_output_csv_path"]).write_bytes(asyncio.run(_deduplicate(state, "pubmed")))

    metadata_reconciliation(state)
    reconciled = _read(state["reconciled_csv_path"])

    assert len(reconciled) > 0
    assert (reconciled["type"] != "").all()


@pytest.mark.parametrize("name", list(SOURCES_WITH_AN_INCOMPLETE_SCHEMA))
def test_unusable_schema_ends_with_a_clear_fatal_error(name, tmp_path, generic_sedici):
    csv_path, config_path, reason, columns = SOURCES_WITH_AN_INCOMPLETE_SCHEMA[name]
    state = _state(tmp_path, csv_path, generic_sedici)
    asyncio.run(_crosswalk(csv_path, config_path, Path(state["generic_source_csv_path"])))

    updates = pre_dedup_sanitizer(state)

    termination = updates["termination"]
    assert (termination["kind"], termination["code"]) == ("fatal", "SANITIZER_SCHEMA_INCOMPLETE")
    context = termination["cause"].context
    assert (context["file"], context["reason"], context["missing_columns"]) == ("source", reason, columns)
    assert not Path(state["dedup_source_csv_path"]).exists(), "no se llama al Deduplicador"


def test_pubmed_type_is_inferred_from_the_citation(tmp_path, generic_sedici):
    csv_path, config_path = SOURCES_THAT_REACH_THE_DEDUPLICATOR["pubmed"]
    state = _state(tmp_path, csv_path, generic_sedici)
    asyncio.run(_crosswalk(csv_path, config_path, Path(state["generic_source_csv_path"])))

    updates = pre_dedup_sanitizer(state)

    inferred = [c for c in updates["applied_corrections"] if c["column"] == "type"]
    assert inferred and {c["cleaned"] for c in inferred} == {"Articulo"}
    # Las citas sin volumen(número) no son evidencia suficiente: van a cuarentena
    pending = _read(updates["pending_to_review_csv_path"])
    assert set(pending["quarantine_reason"]) == {"Sin tipo documental"}


def test_truncated_scopus_export_is_rejected_before_the_deduplicator(tmp_path, generic_sedici):
    """
    `Scopus.csv` está truncado (la última fila tiene 2 de 25 campos y una comilla sin cerrar).
    El crosswalk del backend lo acepta, pero no se puede alinear con la fuente: es un error
    fatal claro (antes el sanitizer lo ignoraba y fallaba la reconciliación).
    """
    csv_path = DATA / "raw" / "Scopus.csv"
    state = _state(tmp_path, csv_path, generic_sedici)
    asyncio.run(_crosswalk(csv_path, CONFIGS / "crosswalk_config_scopus.json", Path(state["generic_source_csv_path"])))

    updates = pre_dedup_sanitizer(state)

    assert updates["termination"]["code"] == "SANITIZER_INPUT_UNREADABLE"


def test_sedici_placeholders_stay_in_the_dedup_copy(tmp_path, generic_sedici):
    """`sedici_input.csv` tiene celdas que el backend rechaza: solo la copia de dedup recibe placeholders."""
    csv_path, config_path = SOURCES_THAT_REACH_THE_DEDUPLICATOR["doaj"]
    state = _state(tmp_path, csv_path, generic_sedici)
    asyncio.run(_crosswalk(csv_path, config_path, Path(state["generic_source_csv_path"])))
    sedici_hash = _sha(Path(state["generic_sedici_csv_path"]))
    assert validate_file(state["generic_sedici_csv_path"]) != [], "el caso real tiene celdas inválidas"

    updates = pre_dedup_sanitizer(state)

    assert _sha(Path(state["generic_sedici_csv_path"])) == sedici_hash
    copy = _read(updates["dedup_sedici_csv_path"])
    assert len(copy) == len(_read(state["generic_sedici_csv_path"])), "no se pierden ítems de la comparación"
    assert copy.isin(["sin dato", "s/f", "desconocido"]).any().any()
    assert all(c["column"] in ("date", "type") for c in updates["applied_corrections"])


# ---------------------------------------------------------------------------
# Casos borde del §4 del informe, sobre una base válida
# ---------------------------------------------------------------------------

_BASE = {"title": "Un título", "author": "Pérez, Juan", "date": "2020", "type": "Articulo", "abstract": "Resumen"}
EDGE_ROWS = {
    "base": {},
    "unicode_separator": {"title": "Título con\u2028separador Unicode"},
    "form_feed": {"title": "Título con\x0cform feed"},
    "huge_cell": {"abstract": "x" * 200_000},
    "only_stop_words": {"author": "de la"},
    "only_pipes": {"author": "||"},
    "empty_title": {"title": ""},
    "city_not_month": {"date": "Mar del Plata, 2010"},
    "year_range": {"date": "1991 / 1993"},
    "no_date_marker": {"date": "-"},
    "duplicate_id": {},
}
EXPECTED_QUARANTINE = {
    "only_stop_words": "Sin autor válido",
    "only_pipes": "Sin autor válido",
    "empty_title": "Sin título",
    "no_date_marker": "Sin fecha",
}


def test_edge_cases_finish_or_go_to_quarantine(tmp_path, generic_sedici):
    rows = []
    for position, (case, overrides) in enumerate(EDGE_ROWS.items(), start=1):
        identifier = "id-1" if case == "duplicate_id" else f"id-{position}"
        rows.append({"id": identifier, "case": case, **_BASE, **overrides})
    source = tmp_path / "edge_source.csv"
    pd.DataFrame(rows).to_csv(source, index=False)
    original_hash = _sha(source)
    state = _state(tmp_path, source, generic_sedici)
    pd.DataFrame(rows).drop(columns=["case"]).to_csv(state["generic_source_csv_path"], index=False)

    updates = pre_dedup_sanitizer(state)
    result = asyncio.run(_deduplicate({**state, **updates}, "edge-cases"))

    assert result.decode("utf-8").startswith("id_document1,id_document2")
    assert _sha(source) == original_hash
    pending = _read(updates["pending_to_review_csv_path"])
    assert dict(zip(pending["case"], pending["quarantine_reason"])) == EXPECTED_QUARANTINE

    sanitized = _read(updates["sanitized_source_csv_path"]).set_index("case")
    assert sanitized.loc["city_not_month", "date"] == "Mar del Plata, 2010", "no es marzo"
    assert sanitized.loc["year_range", "date"] == "1991 / 1993", "el backend compara cada año"
    assert len(sanitized.loc["huge_cell", "abstract"]) == 200_000, "el truncado es solo de la copia"
    keys = sanitized[updates["dedup_row_id_column"]]
    assert keys.is_unique
    assert sanitized.loc["duplicate_id", "id"] == "id-1", "la columna de ID original no se toca"
