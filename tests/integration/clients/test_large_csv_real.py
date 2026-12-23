"""
CSV grandes contra el backend real de Crosswalk y Deduplicador (export de SEDICI de hasta 10.000 filas).

Requiere `make up` (o al menos `docker compose up -d db web` en el backend). Se saltea si no responde.

Cubre los dos problemas que solo aparecen con muchas filas:
  - El backend sirve el resultado del crosswalk **mientras lo escribe**: con 10.000 filas el primer
    `200` trae unas 500 líneas. El cliente tiene que esperar `FINISHED` antes de descargar.
  - El deduplicador compara todos contra todos y avisa su avance con `progress`: el cliente espera
    mientras avance y late en cada cambio.
"""

from __future__ import annotations

import io
import socket
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import pytest
import pytest_asyncio

from packages.bulk_import.clients.crosswalk_client import CrosswalkClient
from packages.bulk_import.clients.deduplicator_client import DeduplicatorClient
from packages.bulk_import.utils.config import config

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA = PROJECT_ROOT / "tests" / "data" / "crosswalk_dedup"
SEDICI_EXPORT = DATA / "repository" / "export_10915_all.csv"
SEDICI_TO_GENERIC = PROJECT_ROOT / "packages" / "bulk_import" / "scripts" / "crosswalk" / "configs" / "export_10915_crosswalkconfig.json"
SOURCE_GENERIC = DATA / "generic_inputs" / "pdf_ingest_output.csv"

SEDICI_ROWS = 10_000


def _reachable(url: str) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 80), timeout=2):
            return True
    except OSError:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _reachable(config.CROSSWALK_API_URL), reason="El backend de Crosswalk/Deduplicador no está levantado"),
]


@pytest.fixture(scope="module")
def sedici_export_10k(tmp_path_factory) -> Path:
    """Export de SEDICI de 10.000 filas: el de pruebas (500 filas) repetido, con ids únicos."""
    base = pd.read_csv(SEDICI_EXPORT, dtype=str).fillna("")
    big = pd.concat([base] * (SEDICI_ROWS // len(base)), ignore_index=True)
    big["id"] = [f"{i}-{value}" for i, value in enumerate(big["id"])]
    path = tmp_path_factory.mktemp("sedici") / "export_10k.csv"
    big.to_csv(path, index=False)
    assert len(big) == SEDICI_ROWS
    return path


@pytest_asyncio.fixture(scope="module")
async def sedici_generic_10k(sedici_export_10k, tmp_path_factory) -> Path:
    async with CrosswalkClient(poll_interval=1, poll_timeout=300) as client:
        content = await client.run_crosswalk(str(sedici_export_10k), str(SEDICI_TO_GENERIC))
    path = tmp_path_factory.mktemp("generic") / "generic_sedici_10k.csv"
    path.write_bytes(content)
    return path


@pytest.mark.asyncio
async def test_crosswalk_of_10k_rows_is_complete(sedici_generic_10k):
    """
    Antes el cliente tomaba el primer `200` y un export de 10.000 filas llegaba con ~500 líneas, sin
    ningún error. Ahora se espera `FINISHED` y llegan todas las filas.
    """
    df = pd.read_csv(sedici_generic_10k, dtype=str).fillna("")

    assert len(df) == SEDICI_ROWS
    assert {"id", "title", "author", "date", "type"} <= set(df.columns)


@pytest.mark.asyncio
async def test_dedup_of_10k_sedici_rows_reports_progress_and_returns_every_row(sedici_generic_10k, tmp_path):
    """
    csv1 = 10.000 filas de SEDICI, csv2 = 3 filas del lote. El resultado trae una fila por cada fila
    de csv1 y el cliente late en cada cambio de `progress` (nunca hacia atrás).
    """
    sedici = pd.read_csv(sedici_generic_10k, dtype=str).fillna("")
    valid = sedici[(sedici[["author", "title", "date", "id", "type"]] != "").all(axis=1)]
    path = tmp_path / "sedici_valid.csv"
    valid.to_csv(path, index=False)
    beats: list[float] = []

    async with DeduplicatorClient(poll_interval=1) as client:      # sin tope: se espera mientras avance
        result = await client.detect_duplicates(str(path), str(SOURCE_GENERIC), "h5-10k", on_progress=beats.append)

    rows = pd.read_csv(io.BytesIO(result), dtype=str)
    assert len(rows) == len(valid)
    assert len(valid) > 9_000
    assert beats[0] == 0.0 and beats == sorted(beats)
    assert len(beats) > 10          # avanzó de a poco: hubo muchos latidos
