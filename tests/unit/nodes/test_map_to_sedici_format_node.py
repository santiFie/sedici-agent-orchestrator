"""
Tests unitarios para el nodo MapToSediciFormat (Paso 5) y CrosswalkRunner.

Módulo bajo prueba: packages/bulk_import/nodes/crosswalk_nodes.py
Función principal: map_to_sedici_format

Verifica:
  - Invocación exitosa de map_to_sedici_format delegando en CrosswalkRunner (de `packages.clients.crosswalk`).
  - Creación automática de directorios de salida.
  - Propagación de excepciones sin envolver (D7 de H4).
  - Con enriquecimiento, el run se corta si una fila llega a SEDICI sin título (D14 de la spec 019).
  - Manejo de columnas espurias ('Unnamed: 0') junto con el filtro de saf_node.
  - Resiliencia del filtrado en Crosswalk ante claves None (campos no delimitados).
"""

import io
import os
import tempfile
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pandas as pd
import pytest

import packages.bulk_import.subgraphs.export as export_module
from packages.bulk_import.nodes.crosswalk_nodes import (
    _save_csv,
    map_to_sedici_format,
)
from packages.clients.crosswalk import CrosswalkRunner
from packages.clients.errors import RequestRejected
from packages.bulk_import.nodes.saf_node import _prepare_dataframe


@pytest.fixture
def mock_crosswalk_state(tmp_path):
    """Genera un estado mínimo con rutas temporales para el nodo map_to_sedici_format."""
    reconciled_path = tmp_path / "reconciled.csv"
    target_config_path = tmp_path / "config_sedici.json"
    sedici_ready_path = tmp_path / "output" / "sedici_ready.csv"

    # CSV reconciliado ficticio
    reconciled_path.write_text(
        "id,title,authors,date\n"
        "1,Mi Articulo,Perez Juan,2024\n",
        encoding="utf-8",
    )

    # Config JSON ficticio
    target_config_path.write_text(
        '[[], {"original_separator": "||", "replace_separator": "||", "file_delimiter": ","}]',
        encoding="utf-8",
    )

    return {
        "reconciled_csv_path": str(reconciled_path),
        "sedici_target_crosswalk_config": str(target_config_path),
        "sedici_ready_csv_path": str(sedici_ready_path),
    }


# ===========================================================================
# 1. Tests de ejecución exitosa
# ===========================================================================

@pytest.mark.asyncio
async def test_map_to_sedici_format_success(mock_crosswalk_state):
    """
    Verifica que map_to_sedici_format invoque a CrosswalkRunner,
    escriba el archivo resultante en disco y retorne un dict vacío.
    """
    expected_csv_content = (
        b"dc.title[es],sedici.creator.person[es],dc.date.issued\n"
        b"Mi Articulo,Perez Juan,2024\n"
    )

    with patch("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.run_crosswalk.return_value = expected_csv_content
        mock_client_cls.return_value = mock_client

        state = mock_crosswalk_state
        result = await map_to_sedici_format(state)

        # La convención del nodo en LangGraph es retornar {}
        assert result == {}

        # Verificar que el cliente fue llamado con los argumentos correctos
        mock_client.run_crosswalk.assert_called_once_with(
            csv_path=state["reconciled_csv_path"],
            config_path=state["sedici_target_crosswalk_config"],
            job_store=ANY,
        )
        job_store = mock_client.run_crosswalk.call_args.kwargs["job_store"]
        assert job_store.path == state["sedici_ready_csv_path"] + ".job.json"

        # Verificar que el archivo de salida fue creado con el contenido esperado
        out_path = state["sedici_ready_csv_path"]
        assert os.path.isfile(out_path)
        with open(out_path, "rb") as fh:
            assert fh.read() == expected_csv_content


@pytest.mark.asyncio
async def test_crosswalk_runner_creates_parent_directories(tmp_path):
    """
    Verifica que CrosswalkRunner._write_output cree automáticamente las carpetas intermedias
    si la ruta de salida apunta a un subdirectorio inexistente.
    """
    nested_output = tmp_path / "deeply" / "nested" / "dir" / "result.csv"
    mock_client = AsyncMock()
    mock_client.run_crosswalk.return_value = b"col1,col2\nval1,val2\n"
    runner = CrosswalkRunner(lambda: mock_client)

    msg = await runner.run("dummy_in.csv", "dummy_cfg.json", str(nested_output))

    assert os.path.isfile(str(nested_output))
    assert "Éxito: Mapeo realizado correctamente" in msg


# ===========================================================================
# 2. Tests de manejo de errores
# ===========================================================================

@pytest.mark.asyncio
async def test_map_to_sedici_format_propagates_api_error(mock_crosswalk_state):
    """
    Verifica que cuando la API de crosswalk falla arrojando un `ServiceError`,
    el nodo map_to_sedici_format la propague sin envolver (la clasifica el error_handler).
    """
    with patch("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.run_crosswalk.side_effect = RequestRejected("crosswalk", "400 Bad Request: Config inválido")
        mock_client_cls.return_value = mock_client

        with pytest.raises(RequestRejected, match="400 Bad Request"):
            await map_to_sedici_format(mock_crosswalk_state)


@pytest.mark.asyncio
async def test_map_to_sedici_format_propagates_unexpected_exception(mock_crosswalk_state):
    """
    Verifica que ante errores inesperados (ej. problemas de I/O) el nodo
    map_to_sedici_format propague la excepción original (D7 de H4).
    """
    with patch("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.run_crosswalk.side_effect = IOError("Error de disco simulado")
        mock_client_cls.return_value = mock_client

        with pytest.raises(IOError, match="Error de disco simulado"):
            await map_to_sedici_format(mock_crosswalk_state)


# ===========================================================================
# Validación del título (spec 019, D14)
# ===========================================================================

@pytest.fixture
def run_with_output(mock_crosswalk_state):
    """Corre `target` (el nodo, por defecto) con un crosswalk que devuelve `output`."""
    async def run(output: str, target=map_to_sedici_format, **state) -> dict:
        client = AsyncMock()
        client.run_crosswalk.return_value = output.encode("utf-8")
        with patch("packages.bulk_import.nodes.crosswalk_nodes.crosswalk_client", return_value=client):
            return await target({**mock_crosswalk_state, "enrichment_enabled": True, **state})

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("output, rows, missing, sample", [
    ("dc.title[es],dc.type\nA,x\n,x\nC,x\n", 3, 1, [2]),
    ("dc.title[es],dc.type\nA,x\n   ,x\nnan,x\n", 3, 2, [2, 3]),
    # El config no mapea el título: ninguna columna `dc.title` (`dc.title.alternative` no es el título)
    ("dc.title.alternative,dc.type\nA,x\nB,x\n", 2, 2, [1, 2]),
    ("dc.title,dc.type\n" + ",x\n" * 9, 9, 9, [1, 2, 3, 4, 5]),
], ids=["una fila", "marcadores de vacío", "sin columna", "muestra acotada"])
async def test_missing_titles_stop_the_run(run_with_output, mock_crosswalk_state, output, rows, missing, sample):
    result = await run_with_output(output)
    termination = result["termination"]
    assert (termination["code"], termination["kind"], termination["node"]) == (
        "SEDICI_TITLE_MISSING", "fatal", "MapToSediciFormat",
    )
    assert termination["cause"].context == {
        "path": mock_crosswalk_state["sedici_ready_csv_path"],
        "config_path": mock_crosswalk_state["sedici_target_crosswalk_config"],
        "rows": rows, "missing": missing, "sample_rows": sample,
    }
    assert f"{missing} de {rows} filas" in termination["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [
    "dc.title[es],dc.type\nA,x\nB,x\n",
    "dc.title,dc.type\nA,x\n",
    "dc.title[es],dc.title[en]\nA,\n,B\n",  # alcanza con el título en un idioma
    "dc.title[es],dc.type\n",               # todo el lote eran duplicados
])
async def test_complete_titles_pass_the_check(run_with_output, output):
    assert await run_with_output(output) == {}


@pytest.mark.asyncio
async def test_title_check_only_runs_with_enrichment(run_with_output):
    """Sin enriquecimiento el comportamiento no cambia."""
    assert await run_with_output("dc.type\nx\n", enrichment_enabled=False) == {}


@pytest.mark.asyncio
async def test_missing_title_stops_the_compiled_graph_before_the_saf(run_with_output, monkeypatch):
    """La finalización corta la exportación: no se genera el SAF ni se llega a DSpace."""
    visited: list[str] = []

    def stub(name: str):
        async def node(state) -> dict:
            visited.append(name)
            return {}
        return node

    for name in ("generate_sedici_target_crosswalk_config", "metadata_corrections", "generate_saf_to_import",
                 "validate_dspace_target", "dry_run_import"):
        monkeypatch.setattr(export_module, name, stub(name))
    graph = await export_module.build_export_subgraph()

    result = await run_with_output("dc.title[es],dc.type\n,x\n", target=graph.ainvoke)

    assert result["termination"]["code"] == "SEDICI_TITLE_MISSING"
    assert visited == ["generate_sedici_target_crosswalk_config"]


# ===========================================================================
# 3. Tests de helpers de compatibilidad
# ===========================================================================

def test_save_csv_helper(tmp_path):
    """Verifica que _save_csv escriba correctamente y cuente filas."""
    out_file = str(tmp_path / "saved.csv")
    csv_bytes = b"colA,colB\n1,2\n3,4\n"
    res = _save_csv(csv_bytes, out_file)

    assert res["status"] == "ok"
    assert res["csv_path"] == out_file
    assert res["row_count"] == 2
    assert os.path.isfile(out_file)


# ===========================================================================
# 4. Tests de detección y neutralización de columnas espurias ('Unnamed: 0')
# ===========================================================================

def test_sedici_output_with_unnamed_cleaned_by_saf_preparation(tmp_path):
    """
    Verifica que si el output del crosswalk contiene una columna 'Unnamed: 0'
    (producto de serializaciones con índice o de comas excedentes),
    la función _prepare_dataframe del nodo SAF la descarte exitosamente.
    """
    csv_with_unnamed = tmp_path / "sedici_with_unnamed.csv"
    # Simula un CSV generado con índice residual y columna válida
    csv_with_unnamed.write_text(
        "Unnamed: 0,dc.title[es],sedici.creator.person[es]\n"
        "0,Titulo de prueba,Autor de prueba\n",
        encoding="utf-8",
    )

    df_prepared = _prepare_dataframe(str(csv_with_unnamed))

    # 'Unnamed: 0' debe haber sido descartada
    assert "Unnamed: 0" not in df_prepared.columns
    # La columna 'files' debe estar presente al inicio
    assert df_prepared.columns[0] == "files"
    # Las columnas legítimas deben mantenerse
    assert "dc.title[es]" in df_prepared.columns
    assert "sedici.creator.person[es]" in df_prepared.columns
    assert len(df_prepared) == 1


def test_crosswalk_script_delete_absent_cols_handles_none_key():
    """
    Verifica que la función deleteAbsentCols del script crosswalk.py
    elimine de forma segura la clave None (generada por DictReader ante
    comas no escapadas) sin lanzar TypeError por fnmatch.
    """
    from pathlib import Path
    import sys
    script_dir = str(Path(__file__).resolve().parents[3] / "packages" / "bulk_import" / "scripts" / "crosswalk")
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    from crosswalk import Crosswalk

    class DummyContext:
        pass

    cw = Crosswalk(DummyContext())

    # Diccionario que simula la salida de csv.DictReader cuando hay comas sin entrecomillar:
    # row[None] = ['valor_extra_1', 'valor_extra_2']
    row_with_none_key = {
        "title": "Mi Titulo",
        None: ["valor_extra_1", "valor_extra_2"],
        "": "campo_vacio",
    }
    cols_to_maintain = ["title"]

    # No debe arrojar excepción TypeError
    cw.deleteAbsentCols(row_with_none_key, cols_to_maintain)

    assert None not in row_with_none_key
    assert "" not in row_with_none_key
    assert "title" in row_with_none_key
