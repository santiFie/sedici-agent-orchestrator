"""
Tests unitarios de la lógica determinista de separadores multivalor (Fase 2, D19 de H6).

Verifican la semántica del motor de crosswalk (`re.sub`), la selección de muestras y
candidatos, y las tres señales de la heurística, con formatos de autores reales.
"""

import pytest

from packages.bulk_import.nodes.source_to_generic.separators import (
    apply_separator,
    candidate_literals,
    data_symbols,
    evaluate_separator,
    format_diagnosis,
    has_doubt,
    multi_value_score,
    rank_samples,
    strong_values,
    truncate_text,
)

SEMICOLON = ["Pérez, Juan; Gómez, Ana", "López, Eva; Díaz, Leo; Ruiz, Mar"]


class TestApplySeparator:

    def test_capture_groups_lose_text_like_the_engine(self):
        """`re.split` conservaría el grupo; el motor reemplaza todo lo que matchea."""
        assert apply_separator("Pérez J.Gómez A.", "regex", r"(\.)(?=[A-Z])") == ["Pérez J", "Gómez A."]

    def test_html_entities_are_decoded_after_separating(self):
        """El `;` de "&amp;" se separa antes de decodificar, igual que en el motor."""
        assert apply_separator("Pérez|G&amp;A", "literal", "|") == ["Pérez", "G&A"]
        assert apply_separator("Pérez;G&amp;A", "literal", ";") == ["Pérez", "G&", "A"]


class TestSamples:

    @pytest.mark.parametrize("value", ["Pérez, Juan; Gómez, Ana", "A | B", "Ana Ruiz, Leo Díaz, Eva Paz", "PérezGómez Ruiz",
                                       "Perez J. Gomez M.", "Pérez J. A. Gómez M."])
    def test_clear_evidence(self, value):
        assert strong_values([value]) == [value]

    @pytest.mark.parametrize("value", ["", "Pérez, Juan", "O'Brien", "Pérez-Gil, A.", "McDonald, R."])
    def test_single_author_has_no_evidence(self, value):
        assert strong_values([value]) == []
        assert multi_value_score(value) == 0

    @pytest.mark.parametrize("value", ["Pérez García, Juan Carlos", "Pérez Juan / Gómez Ana",
                                       "Doe J. Smith", "John F. Kennedy"])
    def test_doubt_is_not_evidence(self, value):
        """Una duda no alcanza para evaluar un separador, pero la resuelve el LLM o el operador."""
        assert has_doubt([value]) and not strong_values([value])

    def test_multi_author_rows_come_first_wherever_they_are(self):
        """El bug que resuelve: las primeras filas tenían un solo autor y no mostraban ningún separador."""
        values = ["Pérez, Juan"] * 50 + SEMICOLON
        assert set(rank_samples(values)[:2]) == set(SEMICOLON)
        assert len(rank_samples(values)) == 3  # sin repetidas


class TestCandidates:

    def test_symbols_come_from_the_data(self):
        assert "%%" in candidate_literals(["Pérez %% Gómez"])

    @pytest.mark.parametrize("value", ["O'Brien-Pérez (UNLP)", "ISO 8601:2004", "J. Pérez", "PeÃ©rez"])
    def test_name_punctuation_is_never_a_separator(self, value):
        assert data_symbols(value) == []

    def test_dot_is_not_a_candidate(self):
        assert "." not in candidate_literals(["Pérez J. Gómez A.; Ruiz M."])


    @pytest.mark.parametrize(("value", "expected"), [
        ("Pérez || Gómez", ["||"]), ("Pérez | Gómez", ["|"]), ("Pérez ;; Gómez", [";;"]), ("Pérez ; Gómez", [";"]),
    ])
    def test_only_separators_that_occur_are_candidates(self, value, expected):
        """Con "|" en los datos cualquier separador parecía dividir la celda: es el separador de salida."""
        assert candidate_literals([value]) == expected


class TestEvaluation:

    @pytest.mark.parametrize(("pattern", "ok"), [(r"(?<=\.)\s+(?=[A-Z])", True), (r"\s+", False), (r",\s*", False)])
    def test_repeated_surname_and_initials_can_be_evaluated(self, pattern, ok):
        """Sin separador explícito también hay evidencia para aceptar o rechazar un patrón."""
        evaluation = evaluate_separator(["Perez J. Gomez M. Rodriguez F.", "Williams K. Brown L."], "regex", pattern)
        assert (evaluation.evaluated, evaluation.ok) == (2, ok)

    def test_absent_separator_is_wrong_with_double_pipe(self):
        values = ["Pérez, Juan || Gómez, Ana", "López, Eva || Díaz, Leo"]
        assert evaluate_separator(values, "literal", "||").ok
        assert not evaluate_separator(values, "literal", ";").ok

    def test_cells_already_joined_with_a_pipe_need_no_separator(self):
        assert evaluate_separator(["Pérez, Juan | Gómez, Ana"], "literal", "||").ok

    @pytest.mark.parametrize("value", ["LEE K; DIAZ M; PAZ R", "LEE; DIAZ M; KIM"])
    def test_uppercase_surnames_are_not_initials(self, value):
        assert evaluate_separator([value], "literal", ";").ok

    @pytest.mark.parametrize("value", [
        "Pérez, Juan Carlos, Gómez, Ana María", "Pérez, Juan Carlos, Gómez, Ana, Ruiz, Mar",
    ])
    def test_comma_between_surname_and_names_is_over_segmentation(self, value):
        evaluation = evaluate_separator([value], "literal", ",")
        assert [issue.signal for issue in evaluation.issues] == ["over_segmentation"]

    def test_right_separator(self):
        assert evaluate_separator(SEMICOLON, "literal", ";").ok

    @pytest.mark.parametrize(("kind", "separator", "signal"), [
        ("literal", "||", "under_segmentation"),
        ("regex", r"[;,]\s*\w", "text_loss"),
    ])
    def test_wrong_separator(self, kind, separator, signal):
        evaluation = evaluate_separator(SEMICOLON, kind, separator)
        assert not evaluation.ok
        assert signal in {issue.signal for issue in evaluation.issues}

    def test_initials_left_alone_are_over_segmentation(self):
        evaluation = evaluate_separator(["Pérez, J., Gómez, A., Ruiz, M."], "literal", ",")
        assert not evaluation.ok
        assert evaluation.issues[0].signal == "over_segmentation"

    @pytest.mark.parametrize(("bad_rows", "ok"), [(2, True), (3, False)])
    def test_tolerates_up_to_20_percent_of_bad_rows(self, bad_rows, ok):
        good = [f"Pérez {i}, Juan; Gómez, Ana" for i in range(10 - bad_rows)]
        bad = [f"Pérez {i}, Juan & Gómez, Ana" for i in range(bad_rows)]
        assert evaluate_separator([*good, *bad], "literal", ";").ok is ok

    def test_nothing_to_evaluate_is_ok(self):
        evaluation = evaluate_separator(["Pérez, Juan"], "literal", ";")
        assert evaluation.ok and evaluation.evaluated == 0

    def test_diagnosis_explains_capture_groups(self):
        pattern = r"(;)\s*"
        text = format_diagnosis(evaluate_separator(SEMICOLON, "regex", pattern), "regex", pattern)
        assert "grupos de captura" in text

    def test_truncation_says_how_much_is_missing(self):
        assert truncate_text("a" * 400, 350).endswith("(+50 caracteres)")
