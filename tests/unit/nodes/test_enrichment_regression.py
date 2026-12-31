"""
Red de regresión del enriquecimiento (spec 019, plan, nivel 1).

Fija lo que `EnrichMetadata` garantiza sin nombrar al servicio que consulta. Los casos describen
qué obras conoce el catálogo (`Work`) y el fixture `catalog` lo traduce al servicio de turno. Se escribió
contra los enriquecedores propios y pasó sin cambios al reemplazarlos por AIRA.

Al cambiar de servicio se reescribe **solo** la sección «Adaptador del catálogo». Si hay que tocar
un caso o una aserción, el cambio rompió una garantía, o es una diferencia que el plan tiene que
declarar (C1–C11).

Todas las filas que se enriquecen tienen DOI o ISBN: la búsqueda por título cambia a propósito (C2).
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import pandas as pd
import pytest

from packages.bulk_import.nodes.correction_node import metadata_corrections
from packages.bulk_import.nodes.crosswalk_nodes import map_to_sedici_format
from packages.bulk_import.nodes.enrichment_nodes import enrich_metadata_node
from packages.bulk_import.nodes.reconciliation_node import metadata_reconciliation
from packages.bulk_import.nodes.saf_node import generate_saf_to_import
from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer
from packages.bulk_import.nodes.target_crosswalk_agent.node import (
    TargetSediciCrosswalkGenerator,
    generate_sedici_target_crosswalk_config,
)
from packages.bulk_import.subgraphs.enrichment import build_enrichment_subgraph
from tests.fixtures.fake_aira import FakeAira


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
    volume: Optional[str] = None
    issue: Optional[str] = None
    pages: Optional[str] = None
    publisher: Optional[str] = None
    language: Optional[str] = None
    abstract: Optional[str] = None


# ---------------------------------------------------------------------------
# Adaptador del catálogo: lo único que cambia con el servicio
# ---------------------------------------------------------------------------

class Catalog(FakeAira):
    """Catálogo simulado: AIRA, con las obras cargadas como `Work`."""

    crash_on: Optional[str] = None      # identificador cuya consulta lanza una excepción no prevista
    slowest_first = False               # las primeras respuestas llegan últimas

    def __init__(self) -> None:
        super().__init__()
        self.on_request = self._crash
        self._works: list[Work] = []

    @property
    def works(self) -> dict[str, dict[str, Any]]:
        self.reverse = self.slowest_first
        return {
            identifier: {
                "title": work.title or "", "authors": list(work.authors), "year": int(work.year) if work.year else None,
                "journal": work.journal, "issn": work.issn, "document_type": work.type,
                "volume": work.volume, "issue": work.issue, "pages": work.pages, "publisher": work.publisher,
                "language": work.language, "abstract": work.abstract,
            }
            for work in self._works for identifier in (work.doi, work.isbn) if identifier
        }

    @works.setter
    def works(self, works: Any) -> None:
        self._works = list(works)

    def _crash(self, items: list[dict[str, Any]]) -> None:
        if self.crash_on and self.crash_on in {item.get("doi") or item.get("isbn") for item in items}:
            raise KeyError("respuesta inesperada")


@pytest.fixture
def catalog():
    """Catálogo vacío, ya conectado al nodo: cada test le carga sus obras."""
    fake = Catalog()
    with patch("packages.bulk_import.nodes.enrichment_nodes.aira_client", fake.client):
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
    def build(*rows: dict[str, str], mapping: dict[str, str] = _MAPPING, extra: tuple[str, ...] = ()) -> Batch:
        """`mapping`: columnas de la fuente y su campo genérico. `extra`: columnas vacías que nadie mapea."""
        source = pd.DataFrame(rows, columns=[*mapping, *extra]).fillna("")
        source.to_csv(tmp_path / "source.csv", index=False)
        generic = source[list(mapping)].rename(columns=mapping).reindex(columns=COLUMNS, fill_value="")
        generic.to_csv(tmp_path / "generic_source.csv", index=False)
        config = [
            [{"left": left, "replace": right, "default": "", "required": False} for left, right in mapping.items()],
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
            "sedici_ready_csv_path": str(tmp_path / "sedici_ready.csv"),
            "saf_output_path": str(tmp_path / "saf"),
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


# --- R12: el título completado llega a SEDICI -----------------------------------

def _run_engine(csv_path: str, config_path: str) -> bytes:
    """
    Crosswalk con la regla del motor del backend: cada mapeo escribe su destino, así que si dos
    columnas van al mismo metadato gana la última, aunque esté vacía.
    """
    mappings, _ = json.loads(Path(config_path).read_text(encoding="utf-8"))
    rows = []
    for row in csv.DictReader(io.StringIO(Path(csv_path).read_text(encoding="utf-8"), newline="")):
        out: dict[str, str] = {}
        for mapping in mappings:
            values = [row.get(left.strip(), "") for left in mapping["left"].split("+")]
            out[mapping["replace"]] = "||".join(value for value in values if value) or mapping.get("default") or ""
        rows.append(out)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


@pytest.fixture
def export(catalog):
    """Del CSV reconciliado al SAF con los nodos reales. Devuelve los títulos de cada `dublin_core.xml`."""
    client = AsyncMock()
    client.run_crosswalk.side_effect = lambda csv_path, config_path, job_store: _run_engine(csv_path, config_path)

    async def run(state: dict[str, Any], llm: tuple[dict[str, str], ...] = ()) -> list[str]:
        """`llm`: mapeos que propone el LLM para las columnas que el código no reconoce."""
        with patch("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client", return_value=client), \
             patch.object(TargetSediciCrosswalkGenerator, "map_with_llm", AsyncMock(return_value=list(llm))):
            state.update(await generate_sedici_target_crosswalk_config(state))
            state.update(await map_to_sedici_format(state))
        assert "termination" not in state, state["termination"]
        state.update(metadata_corrections(state))
        state.update(generate_saf_to_import(state))
        assert "termination" not in state, state["termination"]
        return [
            "".join(
                node.text or "" for node in ElementTree.parse(path).iter("dcvalue")
                if (node.get("element"), node.get("qualifier") or "none") == ("title", "none")
            )
            for path in sorted(Path(state["saf_output_path"]).glob("*/dublin_core.xml"))
        ]

    return run


_NO_TITLE = {"Clave": "id", "Tipo": "type", "DOI": "doi", "ISBN": "isbn"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping, extra", [
    (_NO_TITLE, ()),                              # la fuente no tiene título, como un export de Unpaywall
    ({**_NO_TITLE, "title": "title"}, ()),        # tiene la columna, con el nombre genérico
    ({**_NO_TITLE, "Titulo": "title"}, ()),       # con otro nombre
    ({**_NO_TITLE, "Titulo": "title"}, ("title",)),  # dos columnas de título: la segunda, vacía, no gana
    ({**_NO_TITLE, "Titulo+Subtitulo": "title"}, ()),
], ids=["sin columna", "title", "otro nombre", "dos columnas", "columna compuesta"])
async def test_r12_completed_title_reaches_the_saf(catalog, batch, export, mapping, extra):
    catalog.works = [HARRIS, GELMAN]
    lote = _compound(batch, mapping, extra) if any("+" in left for left in mapping) else batch(
        {"Clave": "a", "Tipo": "Articulo", "DOI": HARRIS.doi},
        {"Clave": "b", "Tipo": "Libro", "ISBN": GELMAN.isbn},
        mapping=mapping, extra=extra,
    )
    state = await lote.run()
    assert await export(state) == [HARRIS.title, GELMAN.title]
    assert list(_read(state["sedici_ready_csv_path"])["dc.title[es]"]) == [HARRIS.title, GELMAN.title]


def _compound(batch, mapping: dict[str, str], extra: tuple[str, ...]) -> Batch:
    """Lote cuyo título sale de dos columnas de la fuente (`left` con `+`), las dos vacías."""
    lote = batch(
        {"Clave": "a", "Tipo": "Articulo", "DOI": HARRIS.doi},
        {"Clave": "b", "Tipo": "Libro", "ISBN": GELMAN.isbn},
        mapping={**_NO_TITLE, "Titulo": "title"}, extra=("Subtitulo", *extra),
    )
    config_path = Path(lote.state["source_crosswalk_config"])
    config_path.write_text(config_path.read_text(encoding="utf-8").replace('"Titulo"', '"Titulo+Subtitulo"'), encoding="utf-8")
    return lote


@pytest.mark.asyncio
@pytest.mark.parametrize("title_column", ["title", "Titulo"])
async def test_r12_titles_of_the_source_do_not_change(catalog, batch, export, title_column):
    """Completar un título no toca los que ya estaban, aunque el catálogo tenga otro."""
    catalog.works = [HARRIS, GELMAN]
    state = await batch(
        {"Clave": "a", title_column: "Mi título", "Tipo": "Articulo", "DOI": HARRIS.doi},
        {"Clave": "b", "Tipo": "Libro", "ISBN": GELMAN.isbn},
        mapping={**_NO_TITLE, title_column: "title"},
    ).run()
    assert await export(state) == ["Mi título", GELMAN.title]


# --- R13: los datos que solo tiene el catálogo llegan a SEDICI (commit 9) -----

FULL = Work(
    doi="10.1/full", title="Obra", authors=("Ana Gómez",), year="2020", type="article", journal="Revista", volume="7",
    issue="2", pages="123-133", publisher="Editorial del catálogo", language="es", abstract="Resumen; del catálogo",
)
_ROW = {"Titulo": "Obra", "Autores": "Gómez, Ana", "Tipo": "Articulo", "DOI": FULL.doi}
_BASE = {"Clave": "id", "Titulo": "title", "Autores": "author", "Tipo": "type", "DOI": "doi"}


@pytest.mark.asyncio
async def test_r13_catalog_only_fields_reach_sedici(catalog, batch, export):
    catalog.works = [FULL]
    state = await batch({"Clave": "a", **_ROW}, mapping=_BASE).run()
    await export(state)
    (row,) = _read(state["sedici_ready_csv_path"]).to_dict("records")
    expected = {
        "sedici.relation.journalVolumeAndIssue[es]": "vol. 7, no. 2", "dc.format.extent[es]": "123-133",
        "dc.publisher[es]": "Editorial del catálogo", "dc.language[es]": "es",
        "dc.description.abstract[es]": "Resumen; del catálogo",
    }
    assert {key: row[key] for key in expected} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("column, llm", [
    ("Editorial", ({"left": "Editorial", "replace": "dc.publisher[es]"},)),
    ("Editorial", ({"left": "Editorial", "replace": "dc.publisher"},)),
    ("Publisher", ()),
    ("publisher", ()),
], ids=["la mapea el LLM", "sin calificador", "otras mayúsculas", "mismo nombre"])
async def test_r13_the_source_value_wins(catalog, batch, export, column, llm):
    """Dos columnas con el mismo destino: el motor se queda con la última, y el catálogo solo completa la fila vacía."""
    catalog.works = [FULL]
    state = await batch(
        {"Clave": "a", **_ROW, column: "Editorial propia"}, {"Clave": "b", **_ROW, "Titulo": "Otra"},
        mapping=_BASE, extra=(column,),
    ).run()
    await export(state, llm)
    df = _read(state["sedici_ready_csv_path"])
    (target,) = [name for name in df.columns if name.startswith("dc.publisher")]
    assert list(df[target]) == ["Editorial propia", FULL.publisher]


@pytest.mark.asyncio
async def test_r13_abstract_of_the_source_is_not_altered(catalog, batch, export):
    """El CSV genérico puede tener el resumen partido por el separador de autores: vale el de la fuente."""
    catalog.works = [FULL]
    lote = batch(
        {"Clave": "a", **_ROW, "Resumen": "Primero; segundo"}, {"Clave": "b", **_ROW, "Titulo": "Otra"},
        mapping={**_BASE, "Resumen": "description"},
    )
    generic = Path(lote.state["generic_source_csv_path"])
    df = _read(generic)
    df["description"] = ["Primero| segundo", ""]
    df.to_csv(generic, index=False)
    state = await lote.run()
    await export(state)
    assert list(_read(state["sedici_ready_csv_path"])["dc.description.abstract[es]"]) == [
        "Primero; segundo", FULL.abstract,
    ]


@pytest.mark.asyncio
async def test_r13_catalog_fills_only_the_rows_the_source_left_empty(catalog, batch, export):
    """Caso real de Springer: volumen y número en dos columnas de la fuente, vacías, con el mismo destino."""
    catalog.works = [FULL]
    target = "sedici.relation.journalVolumeAndIssue"
    llm = tuple({"left": column, "replace": target} for column in ("Journal Volume", "Journal Issue"))
    state = await batch(
        {"Clave": "a", **_ROW, "Journal Volume": "", "Journal Issue": ""},
        {"Clave": "b", **_ROW, "Titulo": "Otra", "Journal Volume": "", "Journal Issue": "9"},
        mapping=_BASE, extra=("Journal Volume", "Journal Issue"),
    ).run()
    reconciled = Path(state["reconciled_csv_path"])
    before = reconciled.read_bytes()
    await export(state, llm)
    assert list(_read(state["sedici_ready_csv_path"])[target]) == ["vol. 7, no. 2", "9"]
    assert reconciled.read_bytes() == before
    assert "volume_issue" not in state["sedici_omitted_columns"]
