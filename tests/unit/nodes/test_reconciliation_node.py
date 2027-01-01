"""
Tests unitarios para el nodo MetadataReconciliation y MetadataReconciler (packages/bulk_import/nodes/reconciliation_node.py).
"""

import json
import os
import pandas as pd
import pytest

from packages.bulk_import.nodes.reconciliation_node import (
    MetadataReconciler,
    load_crosswalk_mappings,
    metadata_reconciliation,
)


class TestMetadataReconciler:
    """Verifica la lógica de filtrado de duplicados y propagación de enriquecimiento."""

    def test_reconcile_rest_format_filters_above_threshold(self):
        """Similitud > umbral_seguro (10) se descarta; <= 10 o ausente se retiene.
        En formato REST: id_document1 es repositorio (SEDICI) y id_document2 es la fuente.
        """
        df_source = pd.DataFrame([
            {"id": "doc_1", "title": "Duplicado Claro", "author": "Perez"},
            {"id": "doc_2", "title": "Baja Similitud", "author": "Gomez"},
            {"id": "doc_3", "title": "No Coincidente", "author": "Lopez"},
        ])

        df_dedup = pd.DataFrame([
            {"id_document1": "sedici_99", "id_document2": "doc_1", "similarity": 95.5},
            {"id_document1": "sedici_88", "id_document2": "doc_2", "similarity": 4.2},
        ])

        reconciler = MetadataReconciler(umbral_seguro=10)
        df_reconciled = reconciler.reconcile(df_dedup, df_source)

        assert len(df_reconciled) == 2
        retained_ids = set(df_reconciled["id"].tolist())
        assert retained_ids == {"doc_2", "doc_3"}

    def test_reconcile_legacy_format(self):
        """Formato legacy con columna 'total'."""
        df_source = pd.DataFrame([
            {"id": "101", "title": "Item A"},
            {"id": "102", "title": "Item B"},
        ])
        df_dedup = pd.DataFrame([
            {"id": "101", "total": 85},
            {"id": "102", "total": 5},
        ])

        reconciler = MetadataReconciler(umbral_seguro=10)
        df_reconciled = reconciler.reconcile(df_dedup, df_source)

        assert len(df_reconciled) == 1
        assert df_reconciled.iloc[0]["id"] == "102"

    def test_propagate_enrichment_fills_blanks(self):
        """Campos vacíos en el reconciliado se completan con los del CSV genérico enriquecido."""
        df_reconciled = pd.DataFrame([
            {"id": "item_1", "title": "Paper 1", "author": "", "doi": ""},
            {"id": "item_2", "title": "Paper 2", "author": "Original Author", "doi": ""},
        ])

        df_generic = pd.DataFrame([
            {"id": "item_1", "author": "Enriched Author 1", "doi": "10.1000/1", "date": "2024"},
            {"id": "item_2", "author": "New Author Should Not Overwrite", "doi": "10.1000/2", "date": "2023"},
        ])

        reconciler = MetadataReconciler()
        df_out = reconciler.propagate_enrichment(df_reconciled, df_generic)

        row1 = df_out[df_out["id"] == "item_1"].iloc[0]
        assert row1["author"] == "Enriched Author 1"
        assert row1["doi"] == "10.1000/1"

        row2 = df_out[df_out["id"] == "item_2"].iloc[0]
        assert row2["author"] == "Original Author"  # No pisa valor preexistente
        assert row2["doi"] == "10.1000/2"


class TestMetadataReconciliationNode:
    """Verifica la ejecución del nodo de LangGraph en disco."""

    def test_metadata_reconciliation_node_execution(self, tmp_path):
        source_csv = tmp_path / "source.csv"
        source_csv.write_text("id,title,author\nitem_A,Paper A,Author A\nitem_B,Paper B,Author B\n")

        dedup_csv = tmp_path / "dedup.csv"
        # id_document2 es el ID de la fuente a filtrar
        dedup_csv.write_text("id_document1,id_document2,similarity\nsedici_1,item_A,99.0\n")

        reconciled_csv = tmp_path / "reconciled.csv"

        state = {
            "source_csv_path": str(source_csv),
            "dedup_output_csv_path": str(dedup_csv),
            "reconciled_csv_path": str(reconciled_csv),
            "umbral_seguro": 10,
        }

        res = metadata_reconciliation(state)
        assert res == {}
        assert os.path.isfile(reconciled_csv)

        df_res = pd.read_csv(reconciled_csv)
        assert len(df_res) == 1
        assert df_res.iloc[0]["id"] == "item_B"

    def test_batch_without_new_items_finishes_as_empty(self, tmp_path):
        """Todo el lote estaba duplicado: no es un error y no sigue hacia la exportación (FR-013)."""
        source_csv = tmp_path / "source.csv"
        source_csv.write_text("id,title\nitem_A,Paper A\nitem_B,Paper B\n")
        dedup_csv = tmp_path / "dedup.csv"
        dedup_csv.write_text(
            "id_document1,id_document2,similarity\nsedici_1,item_A,99.0\nsedici_2,item_B,80.0\n"
        )
        reconciled_csv = tmp_path / "reconciled.csv"

        res = metadata_reconciliation({
            "source_csv_path": str(source_csv),
            "dedup_output_csv_path": str(dedup_csv),
            "reconciled_csv_path": str(reconciled_csv),
            "umbral_seguro": 10,
        })

        termination = res["termination"]
        assert (termination["kind"], termination["code"]) == ("empty_batch", "EMPTY_BATCH")
        assert (termination["phase"], termination["node"]) == ("CrosswalkDedup", "MetadataReconciliation")
        assert "10 %" in termination["message"] and "cuarentena" in termination["message"]
        # El CSV queda escrito, sin filas, para poder revisar el lote
        assert reconciled_csv.read_text() == "id,title\n"

    def test_load_crosswalk_mappings_helper(self, tmp_path):
        cfg = tmp_path / "test_cfg.json"
        content = [
            [
                {"left": "Item Title", "replace": "title"},
                {"left": "Author List", "replace": "author"},
            ],
            {}
        ]
        cfg.write_text(json.dumps(content))

        s2g, g2s = load_crosswalk_mappings(str(cfg))
        assert s2g["Item Title"] == "title"
        assert g2s["title"] == "Item Title"
        assert g2s["author"] == "Author List"

    def test_metadata_reconciliation_drops_synthetic_id_column(self, tmp_path):
        """Verifica que si synthetic_id_column está presente en state, se elimina del CSV final reconciliado."""
        source_csv = tmp_path / "source_syn.csv"
        source_csv.write_text("id,title,author\nitem_A,Paper A,Author A\nitem_B,Paper B,Author B\n")

        dedup_csv = tmp_path / "dedup_syn.csv"
        dedup_csv.write_text("id_document1,id_document2,similarity\nsedici_1,item_A,99.0\n")

        reconciled_csv = tmp_path / "reconciled_syn.csv"

        state = {
            "source_csv_path": str(source_csv),
            "dedup_output_csv_path": str(dedup_csv),
            "reconciled_csv_path": str(reconciled_csv),
            "umbral_seguro": 10,
            "synthetic_id_column": "id",
        }

        res = metadata_reconciliation(state)
        assert res == {}
        assert os.path.isfile(reconciled_csv)

        df_res = pd.read_csv(reconciled_csv)
        assert len(df_res) == 1
        # La columna 'id' fue eliminada
        assert "id" not in df_res.columns
        assert "title" in df_res.columns
        assert df_res.iloc[0]["title"] == "Paper B"


class TestReconciliationWithSanitizerRowKey:
    """
    Sanitizer → Deduplicador (simulado) → reconciliación con la clave de fila.

    Caso DOAJ: el config mapea `doi`→`id` y hay ítems sin DOI. Antes el
    sanitizer escribía `item_N` en la columna `doi` de la fuente y las
    correcciones de fecha de esos ítems quedaban con `row_id = "nan"`.
    """

    def test_items_without_doi_keep_empty_doi_and_get_their_corrections(self, tmp_path):
        from packages.bulk_import.nodes.sanitizer_node import pre_dedup_sanitizer

        config = tmp_path / "doaj.json"
        config.write_text(json.dumps([[
            {"left": "doi", "replace": "id"}, {"left": "Title", "replace": "title"},
            {"left": "Authors", "replace": "author"}, {"left": "Year", "replace": "date"},
            {"left": "Kind", "replace": "type"},
        ], {}]))
        source = tmp_path / "source.csv"
        pd.DataFrame({
            "doi": ["10.1/a", "", "00123"],
            "Title": ["Con DOI", "Sin DOI", "DOI con ceros"],
            "Authors": ["Perez", "Gomez", "Diaz"],
            "Year": ["2021-May", "2021-May", "2020"],
            "Kind": ["Articulo", "Articulo", "Articulo"],
        }).to_csv(source, index=False)
        generic = tmp_path / "generic_source.csv"
        pd.DataFrame({
            "id": ["10.1/a", "", "00123"], "title": ["Con DOI", "Sin DOI", "DOI con ceros"],
            "author": ["Perez", "Gomez", "Diaz"], "date": ["2021-May", "2021-May", "2020"],
            "type": ["Articulo"] * 3,
        }).to_csv(generic, index=False)

        state = {
            "workspace_dir": str(tmp_path),
            "source_csv_path": str(source),
            "generic_source_csv_path": str(generic),
            "source_crosswalk_config": str(config),
            "applied_corrections": [],
        }
        state.update(pre_dedup_sanitizer(state))

        # El Deduplicador marca como duplicado al ítem con DOI "00123"
        dedup = tmp_path / "dedup.csv"
        dedup.write_text("id_document1,id_document2,similarity\nsedici_1,00123,99.0\n")
        state.update({
            "dedup_output_csv_path": str(dedup),
            "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
            "umbral_seguro": 10,
        })
        assert metadata_reconciliation(state) == {}

        df_res = pd.read_csv(state["reconciled_csv_path"], dtype=str, keep_default_na=False)
        assert list(df_res["Title"]) == ["Con DOI", "Sin DOI"]
        assert list(df_res["doi"]) == ["10.1/a", ""], "la clave sintética nunca llega a la columna doi"
        assert list(df_res["Year"]) == ["2021-05", "2021-05"], "la corrección llega también al ítem sin DOI"
        assert "dedup_row_id" not in df_res.columns

    def test_falls_back_to_source_when_sanitized_file_is_missing(self, tmp_path):
        """El setup pone una ruta por defecto: si el sanitizer no la escribió, se usa la fuente."""
        source = tmp_path / "source.csv"
        source.write_text("id,title\na,Uno\nb,Dos\n")
        dedup = tmp_path / "dedup.csv"
        dedup.write_text("id_document1,id_document2,similarity\nsedici_1,a,99.0\n")
        state = {
            "source_csv_path": str(source),
            "sanitized_source_csv_path": str(tmp_path / "no_existe.csv"),
            "dedup_output_csv_path": str(dedup),
            "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
            "umbral_seguro": 10,
        }
        assert metadata_reconciliation(state) == {}
        assert list(pd.read_csv(state["reconciled_csv_path"])["id"]) == ["b"]


class TestCorrectionsWithoutSourceColumn:
    """Correcciones del sanitizer sobre un metadato que la fuente no tiene (Hallazgo 1 de H6)."""

    @staticmethod
    def _run(tmp_path, mappings: list[dict]) -> pd.DataFrame:
        (tmp_path / "source.csv").write_text("PMID,Title,dedup_row_id\n1,Uno,row_1\n2,Dos,row_2\n", encoding="utf-8")
        (tmp_path / "dedup.csv").write_text("id_document1,id_document2,similarity\n", encoding="utf-8")
        (tmp_path / "config.json").write_text(json.dumps([mappings, {}]), encoding="utf-8")
        metadata_reconciliation({
            "source_name": "pubmed",
            "workspace_dir": str(tmp_path),
            "source_csv_path": str(tmp_path / "source.csv"),
            "dedup_output_csv_path": str(tmp_path / "dedup.csv"),
            "source_crosswalk_config": str(tmp_path / "config.json"),
            "reconciled_csv_path": str(tmp_path / "reconciled.csv"),
            "dedup_row_id_column": "dedup_row_id",
            "applied_corrections": [{"row_id": "row_2", "column": "type", "original": "", "cleaned": "Articulo"}],
        })
        return pd.read_csv(tmp_path / "reconciled.csv", dtype=str, keep_default_na=False)

    def test_inferred_value_creates_the_generic_column(self, tmp_path):
        """Antes se perdía en silencio: el `type` inferido de PubMed no llegaba a SEDICI."""
        df = self._run(tmp_path, [{"left": "PMID", "replace": "id"}, {"left": "Title", "replace": "title"}])
        assert list(df["type"]) == ["", "Articulo"]

    def test_mapped_column_missing_in_the_source_is_warned(self, tmp_path, caplog):
        df = self._run(tmp_path, [{"left": "PMID", "replace": "id"}, {"left": "Tipo", "replace": "type"}])
        assert "type" not in df.columns
        assert "sin aplicar" in caplog.text


class TestSourceRegexSeparator:
    """El regex de la fuente separa autores y temas, nunca los títulos (D20 de H6)."""

    GLUED = r"(?<=[a-z])(?=[A-Z])"

    def _reconcile(self, tmp_path, pattern, left="Authors", extra_state=None) -> pd.DataFrame:
        source = tmp_path / "source.csv"
        pd.DataFrame({
            "id": ["a", "b"], "Title": ["Diphotons at 75 GeV", "Otro"],
            "Authors": ["G. AadE. AakvaagB. Abbott", None], "Authors2": ["PérezGómez", None],
        }).to_csv(source, index=False)
        dedup = tmp_path / "dedup.csv"
        dedup.write_text("id_document1,id_document2,similarity\n", encoding="utf-8")
        config = tmp_path / "config.json"
        options = {"original_separator": "||", "replace_separator": "|", "file_delimiter": ","}
        config.write_text(json.dumps([
            [{"left": "Title", "replace": "title"}, {"left": left, "replace": "author"}],
            {**options, **({"separator_regex": pattern} if pattern else {})},
        ]), encoding="utf-8")
        metadata_reconciliation({
            "source_csv_path": str(source), "dedup_output_csv_path": str(dedup),
            "reconciled_csv_path": str(tmp_path / "out.csv"), "source_crosswalk_config": str(config),
            **(extra_state or {}),
        })
        return pd.read_csv(tmp_path / "out.csv", dtype=str)

    def test_splits_authors_and_keeps_titles(self, tmp_path):
        result = self._reconcile(tmp_path, self.GLUED)
        assert result["Authors"][0] == "G. Aad|E. Aakvaag|B. Abbott"
        assert result["Title"][0] == "Diphotons at 75 GeV"
        assert pd.isna(result["Authors"][1])

    def test_covers_every_column_of_a_wildcard(self, tmp_path):
        result = self._reconcile(tmp_path, self.GLUED, left="Authors*")
        assert result["Authors"][0].count("|") == 2
        assert result["Authors2"][0] == "Pérez|Gómez"

    @pytest.mark.parametrize("pattern", [None, "(["])
    def test_without_a_usable_regex_nothing_changes(self, tmp_path, pattern):
        assert self._reconcile(tmp_path, pattern)["Authors"][0] == "G. AadE. AakvaagB. Abbott"

    def test_enriched_values_are_not_split_again(self, tmp_path):
        """El valor enriquecido ya viene separado con "|": el regex partiría "McDonald"."""
        generic = tmp_path / "generic.csv"
        pd.DataFrame({"id": ["b"], "author": ["McDonald, R.|Paz, E."]}).to_csv(generic, index=False)
        result = self._reconcile(
            tmp_path, self.GLUED, extra_state={"enrichment_enabled": True, "generic_source_csv_path": str(generic)},
        )
        assert result["Authors"][1] == "McDonald, R.|Paz, E."
