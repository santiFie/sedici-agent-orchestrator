"""Tests de las reglas puras del enriquecimiento (`enrichment_rules.py`, spec 019, D15)."""

from __future__ import annotations

import pytest

from packages.bulk_import.nodes.enrichment_rules import (
    ENRICHABLE_COLUMNS,
    generic_columns,
    is_part_of_volume,
    is_same_title,
    lookup_record,
    missing_columns,
)
from packages.clients.aira import WorkMetadata


@pytest.mark.parametrize("title, catalog", [
    # Pares reales: título de la editorial (Crossref) y de OpenLibrary para el mismo ISBN
    ("Learning MATLAB", "Learning MATLAB: A Problem Solving Approach"),
    ("The Capable Executive", "Capable Executive: Effective Performance in Senior Management"),
    ("Das Dritte Reich", "Das Dritte Reich (Oldenbourg Grundriss Der Geschichte) (German Edition)"),
    ("Mudanças na classe política brasileira", "Mudancas Na Classe Politica Brasileira"),
    ("Introducción a la teoría de numéros. Ejemplos y algoritmos", "Introducción a la teoría de números: Ejemplos y algoritmos"),
])
def test_same_book_with_another_wording(title, catalog):
    assert is_same_title(title, catalog) and is_same_title(catalog, title)


@pytest.mark.parametrize("title, catalog", [
    # Capítulos y ponencias reales de SEDICI, con el volumen que devolvió su ISBN
    ("La subjetividad cartesiana", "Introducción a la filosofía y a la argumentación filosófica"),
    (
        "Contenidos para la Televisión Digital Argentina",
        "Construyendo historia (s), ver para creer en la televisión: relatos y narrativas en la televisión digital argentina",
    ),
    ("A collaborative learning approach and its evaluation", "Education for the 21st century: impact of ICT"),
    # Libros distintos con títulos parecidos
    ("Introducción a la teoría del delito", "Introducción a la teoría de números: Ejemplos y algoritmos"),
    ("Introducción", "Introducción a la filosofía"),
    ("???", "Introducción a la filosofía"),
])
def test_another_work(title, catalog):
    assert not is_same_title(title, catalog)


@pytest.mark.parametrize("document_type, expected", [
    ("Capítulo de libro", True), ("Capitulo de libro", True), ("book-chapter", True), ("conference-paper", True),
    ("Objeto de conferencia", True), ("Ponencia", True), ("Resumen", True),
    ("Libro", False), ("book", False), ("Articulo", False), ("Tesis de doctorado", False), ("", False), (None, False),
])
def test_part_of_volume(document_type, expected):
    assert is_part_of_volume(document_type) is expected


def test_lookup_record_ignores_empty_markers_and_isbn_of_parts():
    record = lookup_record(3, {"title": " T ", "doi": "nan", "isbn": "978-1", "type": "Libro"})
    assert (record.record_id, record.title, record.doi, record.isbn) == ("3", "T", "", "978-1")
    record = lookup_record(0, {"doi": "10.1/a", "isbn": "978-1", "type": "book-chapter"})
    assert record.identifiers() == {"doi": "10.1/a"}


def _metadata(**values) -> WorkMetadata:
    return WorkMetadata(**{**dict.fromkeys(WorkMetadata.model_fields), "title": "T", "authors": (), **values})


def test_generic_columns_skip_what_says_nothing():
    assert generic_columns(_metadata(authors=("A", " ", "nan"), journal="None", document_type="other")) == {
        "title": "T", "author": "A",
    }


@pytest.mark.parametrize("document_type, isbn", [("book", "978-1"), ("book-chapter", None)])
def test_isbn_of_the_volume_is_not_a_datum_of_the_chapter(document_type, isbn):
    assert generic_columns(_metadata(document_type=document_type, isbn="978-1")).get("isbn") == isbn


@pytest.mark.parametrize("values, column, expected", [
    ({"volume": "7", "issue": "2"}, "volume_issue", "vol. 7, no. 2"),  # el formato de SEDICI
    ({"volume": "7"}, "volume_issue", "vol. 7"), ({"issue": "2"}, "volume_issue", "no. 2"),
    ({}, "volume_issue", None),
    ({"pages": "123-133", "extent": "246 p."}, "pages", "123-133"), ({"extent": "246 p."}, "pages", "246 p."),
    ({"pages": "e12–e19"}, "pages", "e12–e19"), ({"pages": "1-5, 8"}, "pages", "1-5, 8"),
    ({"pages": "165"}, "pages", None), ({"pages": "e0123"}, "pages", None),  # número de artículo
    ({"pages": "165", "extent": "246 p."}, "pages", "246 p."),
    ({"extent": "246 p.", "document_type": "book-chapter"}, "pages", None),  # la extensión del libro
    ({"language": "es", "abstract": "R"}, "description", "R"), ({"language": "es-AR", "abstract": "R"}, "description", "R"),
    ({"language": "en", "abstract": "R"}, "description", None), ({"abstract": "R"}, "description", None),
])
def test_catalog_only_data(values, column, expected):
    assert generic_columns(_metadata(**values)).get(column) == expected


def test_every_completed_column_reaches_the_reviewer():
    """`review_columns` recorre `ENRICHABLE_COLUMNS`: un campo que falte ahí no se mostraría."""
    full = _metadata(authors=("A",), year=2020, document_type="book", journal="J", doi="D", isbn="I", issn="S",
                     volume="7", issue="2", pages="1-9", publisher="P", language="es", abstract="R")
    assert set(generic_columns(full)) == set(ENRICHABLE_COLUMNS)


def test_missing_columns_never_replaces_a_value():
    row = {"title": "Propio", "author": "", "date": "nan"}
    assert missing_columns(row, {"title": "X", "author": "A", "date": "2020", "issn": "1"}) == {
        "author": "A", "date": "2020", "issn": "1",
    }
