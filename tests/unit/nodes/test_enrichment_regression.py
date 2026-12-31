"""
Red de regresión del enriquecimiento (spec 019, plan, nivel 1).

Fija lo que `EnrichMetadata` garantiza sin nombrar al servicio que consulta. Los casos describen
qué obras conoce el catálogo (`Work`) y el fixture `catalog` lo traduce al servicio de turno: hoy,
dobles de los enriquecedores propios; con AIRA, su API simulada.

Al cambiar de servicio se reescribe **solo** la sección «Adaptador del catálogo». Si hay que tocar
un caso o una aserción, el cambio rompió una garantía, o es una diferencia que el plan tiene que
declarar (C1–C11).

Todas las filas que se enriquecen tienen DOI o ISBN: la búsqueda por título cambia a propósito (C2).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional
from unittest.mock import patch

import pandas as pd
import pytest

from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node
from packages.bulk_import.nodes.reconciliation_node import metadata_reconciliation
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph


@dataclass(frozen=True)
class Work:
    """Una obra del catálogo. Se busca por `doi` o por `isbn`."""

    doi: str = ""
    isbn: str = ""
    title: Optional[str] = None
    authors: tuple[str, ...] = ()
    year: Optional[str] = None
    journal: Optional[str] = None
    issn: Optional[str] = None
    type: Optional[str] = None


# ---------------------------------------------------------------------------
# Adaptador del catálogo: lo único que cambia con el servicio
# ---------------------------------------------------------------------------

_ENRICHMENT = "packages.bulk_import.nodes.enrichment_nodes"


@dataclass
class Catalog:
    """Catálogo simulado. `queries` guarda los identificadores consultados."""

    works: list[Work] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    crash_on: Optional[str] = None      # identificador cuya consulta lanza una excepción no prevista
    slowest_first: bool = False         # las primeras respuestas llegan últimas
    closed: bool = False


def _generic_columns(work: Work) -> dict[str, Any]:
    """La obra, como la devuelve un enriquecedor con `schema="generic"`."""
    columns = {
        "title": work.title, "author": " || ".join(work.authors), "date": work.year,
        "citation": work.journal, "issn": work.issn, "type": work.type,
    }
    return {name: value for name, value in columns.items() if value not in (None, "")}


class _FakeProvider:
    """Doble de un enriquecedor propio: solo responde por los identificadores que le tocan."""

    def __init__(self, catalog: Catalog, name: str) -> None:
        self._catalog, self._name = catalog, name

    async def _find(self, key: str, value: str) -> dict[str, Any]:
        catalog = self._catalog
        catalog.queries.append(value)
        if value == catalog.crash_on:
            raise KeyError("respuesta inesperada")
        if catalog.slowest_first:
            await asyncio.sleep(0.03 / len(catalog.queries))
        return next((_generic_columns(work) for work in catalog.works if getattr(work, key) == value), {})

    async def enrich_by_doi(self, doi: str, schema: str = "generic") -> dict[str, Any]:
        return await self._find("doi", doi) if self._name == "crossref" else {}

    async def enrich_by_isbn(self, isbn: str, schema: str = "generic") -> dict[str, Any]:
        return await self._find("isbn", isbn) if self._name == "openlibrary" else {}

    async def enrich_by_title(self, title: str, schema: str = "generic") -> dict[str, Any]:
        return {}

    async def enrich_by_issn(self, issn: str, schema: str = "generic") -> dict[str, Any]:
        return {}

    async def aclose(self) -> None:
        self._catalog.closed = True


@pytest.fixture
def catalog():
    """Catálogo vacío, ya conectado al nodo: cada test le carga sus obras."""
    fake = Catalog()
    health = {name: True for name in ("crossref", "openalex", "doi_negotiation", "openlibrary")}
    with patch(f"{_ENRICHMENT}.EnricherFactory.create", side_effect=lambda name: _FakeProvider(fake, name)), \
         patch(f"{_ENRICHMENT}._check_provider_health", return_value=health):
        yield fake


# ---------------------------------------------------------------------------
# Casos: no dependen del servicio
# ---------------------------------------------------------------------------

COLUMNS = ["id", "title", "author", "date", "type", "doi", "isbn", "issn", "citation"]

HARRIS = Work(
    doi="10.1038/s41586-020-2649-2", title="Array programming with NumPy",
    authors=("Charles R. Harris", "K. Jarrod Millman"), year="2020", journal="Nature",
    issn="0028-0836", type="article",
)
GELMAN = Work(
    isbn="9781439840955", title="Bayesian Data Analysis", authors=("Andrew Gelman", "John B. Carlin"),
    year="2013", type="book",
)


def _read(path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


@pytest.fixture
def generic_csv(tmp_path):
    """Escribe el CSV genérico (las columnas que faltan en una fila quedan vacías) y devuelve su ruta."""
    def write(*rows: dict[str, str]):
        path = tmp_path / "generic_source.csv"
        pd.DataFrame(rows, columns=COLUMNS).fillna("").to_csv(path, index=False)
        return path

    return write


async def _enrich(path) -> pd.DataFrame:
    result = await enrich_metadata_node({"generic_source_csv_path": str(path), "enrichment_enabled": True})
    assert "termination" not in result and "node_errors" not in result
    return _read(path)


# --- R1, R2, R5, R6, R7: qué se escribe en una fila --------------------------

@pytest.mark.asyncio
async def test_r1_existing_values_never_change(catalog, generic_csv):
    catalog.works = [HARRIS]
    own = {
        "id": "1", "title": "Mi título", "author": "Perez, Juan", "date": "1999", "type": "Tesis",
        "doi": HARRIS.doi, "isbn": "", "issn": "1111-2222", "citation": "Mi revista",
    }
    after = await _enrich(generic_csv(own))
    assert after.iloc[0].to_dict() == own


@pytest.mark.asyncio
@pytest.mark.parametrize("work, key", [(HARRIS, "doi"), (GELMAN, "isbn")], ids=["doi", "isbn"])
async def test_r2_empty_fields_are_completed(catalog, generic_csv, work, key):
    catalog.works = [work]
    after = await _enrich(generic_csv({"id": "1", "title": work.title, key: getattr(work, key)}))
    row = after.iloc[0]
    assert row["author"] == " || ".join(work.authors)  # R5
    assert row["date"] == work.year
    assert row["type"] == work.type
    assert row["citation"] == (work.journal or "")
    assert row["issn"] == (work.issn or "")
    assert row[key] == getattr(work, key)


@pytest.mark.asyncio
async def test_r2_missing_title_is_completed(catalog, generic_csv):
    catalog.works = [HARRIS]
    after = await _enrich(generic_csv({"id": "1", "doi": HARRIS.doi}))
    assert after.iloc[0]["title"] == HARRIS.title


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", "nan", "None", "   "])
async def test_r6_empty_markers_in_the_row_are_completed(catalog, generic_csv, empty):
    catalog.works = [HARRIS]
    after = await _enrich(generic_csv({"id": "1", "title": "T", "author": empty, "doi": HARRIS.doi}))
    assert after.iloc[0]["author"] == "Charles R. Harris || K. Jarrod Millman"


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [None, "nan", "None", "  "])
async def test_r6_empty_markers_in_the_response_are_not_written(catalog, generic_csv, empty):
    catalog.works = [Work(doi="10.1/a", title="T", authors=("Ana Gomez",), journal=empty)]
    after = await _enrich(generic_csv({"id": "1", "title": "T", "doi": "10.1/a"}))
    assert after.iloc[0]["author"] == "Ana Gomez"
    assert after.iloc[0]["citation"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["nan", "None", "  "])
async def test_r6_empty_markers_are_not_identifiers(catalog, generic_csv, identifier):
    after = await _enrich(generic_csv({"id": "1", "title": "T", "doi": identifier, "isbn": identifier}))
    assert catalog.queries == []
    assert after.iloc[0]["title"] == "T"


@pytest.mark.asyncio
@pytest.mark.parametrize("key, value", [("doi", "10.1234/no-existe"), ("isbn", "9780000000002")])
async def test_r7_unknown_work_leaves_the_row_untouched(catalog, generic_csv, key, value):
    path = generic_csv({"id": "1", "title": "T", "date": "2001", key: value})
    before = _read(path)
    pd.testing.assert_frame_equal(await _enrich(path), before)
    assert value in catalog.queries  # se consultó: no se salteó


# --- R3, R4: identidad de las filas -------------------------------------------

@pytest.mark.asyncio
async def test_r3_rows_ids_and_order_are_kept(catalog, generic_csv):
    catalog.works = [HARRIS]
    ids = ["007", "7", "7", "", "abc"]
    rows = [{"id": id_, "title": f"T{i}", "doi": HARRIS.doi if i % 2 else ""} for i, id_ in enumerate(ids)]
    after = await _enrich(generic_csv(*rows))
    assert list(after["id"]) == ids
    assert list(after["title"]) == [f"T{i}" for i in range(5)]
    assert [bool(author) for author in after["author"]] == [False, True, False, True, False]


@pytest.mark.asyncio
async def test_r4_each_row_gets_its_own_work(catalog, generic_csv):
    """Con más filas que una tanda y respuestas en otro orden, ninguna recibe los datos de otra."""
    count = 60
    catalog.works = [Work(doi=f"10.1/{i}", authors=(f"Autor {i}",), year=str(1960 + i)) for i in range(count)]
    catalog.slowest_first = True
    after = await _enrich(generic_csv(*({"id": str(i), "title": f"T{i}", "doi": f"10.1/{i}"} for i in range(count))))
    assert list(after["author"]) == [f"Autor {i}" for i in range(count)]
    assert list(after["date"]) == [str(1960 + i) for i in range(count)]


# --- R8, R9: fallas y casos en los que no se consulta ----------------------------

@pytest.mark.asyncio
async def test_r8_unexpected_error_escapes_and_keeps_the_csv(catalog, generic_csv):
    catalog.works, catalog.crash_on = [HARRIS], "10.1/bug"
    path = generic_csv({"id": "1", "title": "A", "doi": HARRIS.doi}, {"id": "2", "title": "B", "doi": "10.1/bug"})
    before = path.read_bytes()
    with pytest.raises(KeyError):
        await enrich_metadata_node({"generic_source_csv_path": str(path), "enrichment_enabled": True})
    assert path.read_bytes() == before
    assert catalog.closed


@pytest.mark.asyncio
async def test_r9_missing_csv_is_reported_without_queries(catalog, tmp_path):
    result = await enrich_metadata_node({"generic_source_csv_path": str(tmp_path / "no_existe.csv")})
    assert result["termination"]["code"] == "GENERIC_CSV_MISSING"
    assert catalog.queries == []


@pytest.mark.asyncio
async def test_r9_disabled_enrichment_makes_no_queries(catalog, generic_csv):
    catalog.works = [HARRIS]
    path = generic_csv({"id": "1", "title": "T", "doi": HARRIS.doi})
    before = path.read_bytes()
    graph = await build_enrichment_subgraph()
    await graph.ainvoke({"generic_source_csv_path": str(path), "enrichment_enabled": False})
    assert catalog.queries == [] and path.read_bytes() == before


# --- R10, R11: el dato recorre los nodos siguientes ---------------------------

# Columna de la fuente → columna genérica. `Autores` tiene otro nombre; `date` no existe en la fuente
_MAPPING = {"Clave": "id", "Titulo": "title", "Autores": "author", "Tipo": "type", "DOI": "doi"}


@dataclass
class Batch:
    """Un lote ya convertido al formato genérico, con todo lo que necesitan los nodos siguientes."""

    state: dict[str, Any]

    async def run(self) -> dict[str, Any]:
        """`EnrichMetadata` → `PreDedupSanitizer` → `MetadataReconciliation`, sin duplicados."""
        self.state.update(await enrich_metadata_node(self.state))
        self.state.update(pre_dedup_sanitizer(self.state))
        assert "termination" not in self.state, self.state["termination"]
        self.state.update(metadata_reconciliation(self.state))
        return self.state


@pytest.fixture
def batch(tmp_path):
    def build(*rows: dict[str, str]) -> Batch:
        source = pd.DataFrame(rows, columns=list(_MAPPING)).fillna("")
        source.to_csv(tmp_path / "source.csv", index=False)
        generic = source.rename(columns=_MAPPING).reindex(columns=COLUMNS, fill_value="")
        generic.to_csv(tmp_path / "generic_source.csv", index=False)
        config = [
            [{"left": left, "replace": right, "default": "", "required": False} for left, right in _MAPPING.items()],
            {"original_separator": "||", "replace_separator": "||", "file_delimiter": ","},
        ]
        (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
        (tmp_path / "dedup.csv").write_text("id_document1,id_document2,similarity\n", encoding="utf-8")
        return Batch({
            "workspace_dir": str(tmp_path),
            "enrichment_enabled": True,
            "source_csv_path": str(tmp_path / "source.csv"),
            "generic_source_csv_path": str(tmp_path / "generic_source.csv"),
            "source_crosswalk_config": str(tmp_path / "config.json"),
            "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
            "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
        })

    return build


@pytest.mark.asyncio
async def test_r10_enriched_data_reaches_the_reconciled_csv(catalog, batch):
    """La fila sin autor ni fecha se completa, se puede deduplicar y conserva el dato hasta el final."""
    catalog.works = [HARRIS]
    lote = batch(
        {"Clave": "a", "Titulo": HARRIS.title, "Tipo": "Articulo", "DOI": HARRIS.doi},
        {"Clave": "b", "Titulo": "Obra incompleta", "Tipo": "Articulo"},
    )
    state = await lote.run()

    reconciled = _read(state["reconciled_csv_path"])
    assert list(reconciled["Clave"]) == ["a"]
    row = reconciled.iloc[0]
    assert row["Autores"] == "Charles R. Harris || K. Jarrod Millman"  # la columna con el nombre de la fuente
    assert row["date"] == "2020"                                       # la que la fuente no tenía
    assert row["issn"] == "0028-0836"
    assert row["Titulo"] == HARRIS.title and row["Tipo"] == "Articulo"
    assert list(_read(state["dedup_source_csv_path"])["author"]) == ["Charles R. Harris || K. Jarrod Millman"]


@pytest.mark.asyncio
async def test_r11_quarantined_rows_keep_the_source_columns(catalog, batch, tmp_path):
    """La cuarentena conserva las columnas de la fuente, el motivo y las filas que dejó otra etapa."""
    catalog.works = [HARRIS]
    pending = tmp_path / "pending_to_review.csv"
    pending.write_text("Clave,Titulo,correction_notes\nprevia,Fila de la curación,nota\n", encoding="utf-8")
    lote = batch(
        {"Clave": "a", "Titulo": HARRIS.title, "Tipo": "Articulo", "DOI": HARRIS.doi},
        {"Clave": "b", "Titulo": "Obra incompleta", "Autores": "Gomez, Ana", "Tipo": "Articulo"},
    )
    lote.state["pending_to_review_csv_path"] = str(pending)
    await lote.run()

    rows = _read(pending).to_dict("records")
    assert [row["Clave"] for row in rows] == ["previa", "b"]
    assert rows[0]["correction_notes"] == "nota"
    expected = {
        "Titulo": "Obra incompleta", "Autores": "Gomez, Ana", "Tipo": "Articulo", "DOI": "",
        "dedup_row_id": "b", "quarantine_reason": "Sin fecha",
    }
    assert {key: rows[1][key] for key in expected} == expected
