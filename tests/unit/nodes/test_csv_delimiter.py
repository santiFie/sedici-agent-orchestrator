"""Detección del delimitador de columnas del CSV (`detect_delimiter`)."""

import csv

import pytest

from packages.bulk_import.nodes.crosswalk_base.helpers import detect_delimiter


@pytest.mark.parametrize(("sample", "expected"), [
    ("title,author\nUno,Pérez; Gómez; Díaz\n", ","),       # el ";" separa autores, no columnas
    ("title;author\nUno;Pérez, Juan\n", ";"),
    ("title\tauthor\nUno\tPérez, Juan\n", "\t"),
    ("IDMA|Título|Director\n1|Uno|Pérez, Juan%Gómez, Ana\n", "|"),
    ('"Autor, principal";"Título"\n"a";"b"\n', ";"),       # la coma está dentro de las comillas
    ("title\nUno\n", ","),
    ("", ","),
])
def test_delimiter_comes_from_the_header(sample, expected):
    assert detect_delimiter(sample) == expected


def test_a_letter_is_never_a_delimiter():
    """Con comas irregulares y una "U" por fila, `csv.Sniffer` elige la "U"."""
    sample = "URL,Title\n" + "".join(f"aU{i},b{', c' * i}\n" for i in range(1, 8))
    assert csv.Sniffer().sniff(sample).delimiter == "U"
    assert detect_delimiter(sample) == ","
