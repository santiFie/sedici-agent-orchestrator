"""
Archivos de los runs: entradas, workspace y artefactos (decisión D8 de la fase 2).

Estructura en el volumen compartido (`APP_DATA_DIR`, `/data` en Docker):

    {data_dir}/runs/{run_id}/
        inputs/      archivos subidos (CSV de origen, exportación de SEDICI, CSV de un HITL)
        work/        efímeros del pipeline (workspace_dir); se borra al cerrar el run
        artifacts/   resultados descargables (dedup, pendientes, CSV listo, SAF, mapfile)

La api y el worker-pipeline montan el mismo volumen en la misma ruta, así las
rutas que el grafo guarda en su estado (y en el checkpoint) valen en los dos
procesos. La interfaz `ArtifactStore` aísla ese detalle: pasar a S3 (fase 5)
cambia esta clase, no a quienes la usan.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from packages.platform.config import get_settings

CHUNK_SIZE = 1024 * 1024


class UploadTooLargeError(ValueError):
    """El archivo subido supera `APP_MAX_UPLOAD_MB`."""


@dataclass(frozen=True)
class ArtifactSpec:
    """Un artefacto descargable: su clave en la URL, su nombre y dónde lo escribe el pipeline."""

    key: str
    label: str
    filename: str          # nombre dentro de artifacts/
    is_dir: bool = False   # el SAF es un directorio: se descarga comprimido


# Lista fija de lo que tiene sentido que el usuario vea y descargue (D17).
ARTIFACTS: tuple[ArtifactSpec, ...] = (
    ArtifactSpec("dedup", "Resultado de la deduplicación", "dedup.csv"),
    ArtifactSpec("pending", "Ítems en cuarentena (revisión manual)", "pending_to_review.csv"),
    ArtifactSpec("sedici_ready", "CSV listo para SEDICI", "sedici_ready.csv"),
    ArtifactSpec("saf", "Paquete SAF", "saf_output", is_dir=True),
    ArtifactSpec("mapfile", "Mapfile de DSpace (ítems importados)", "mapfile.txt"),
)
ARTIFACTS_BY_KEY = {spec.key: spec for spec in ARTIFACTS}


@dataclass(frozen=True)
class ArtifactInfo:
    spec: ArtifactSpec
    size: int  # bytes (para el SAF, la suma de sus archivos)

    @property
    def download_name(self) -> str:
        return f"{self.spec.filename}.zip" if self.spec.is_dir else self.spec.filename


@dataclass(frozen=True)
class RunPaths:
    root: Path
    inputs: Path
    work: Path
    artifacts: Path

    def artifact(self, key: str) -> Path:
        return self.artifacts / ARTIFACTS_BY_KEY[key].filename


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(name: str, default: str = "archivo") -> str:
    """Nombre de archivo sin rutas ni caracteres raros (el nombre lo eligió el usuario)."""
    base = os.path.basename(name or "").strip()
    cleaned = _SAFE_NAME.sub("_", base).strip("._")
    return cleaned[:120] or default


class ArtifactStore:
    """Almacenamiento en disco sobre el volumen compartido."""

    def __init__(self, data_dir: str | os.PathLike[str] | None = None, max_upload_mb: int | None = None) -> None:
        settings = get_settings()
        self.root = Path(data_dir or settings.data_dir).resolve()
        self.max_upload_bytes = (max_upload_mb or settings.max_upload_mb) * 1024 * 1024

    def paths(self, run_id: uuid.UUID) -> RunPaths:
        root = self.root / "runs" / str(run_id)
        return RunPaths(root=root, inputs=root / "inputs", work=root / "work", artifacts=root / "artifacts")

    def prepare(self, run_id: uuid.UUID) -> RunPaths:
        """Crea las carpetas del run."""
        paths = self.paths(run_id)
        for directory in (paths.inputs, paths.work, paths.artifacts):
            directory.mkdir(parents=True, exist_ok=True)
        return paths

    def save_input(self, run_id: uuid.UUID, filename: str, stream: BinaryIO) -> Path:
        """
        Guarda un archivo subido en `inputs/`, por bloques (sin cargarlo entero en memoria).

        Raises:
            UploadTooLargeError: si supera el límite; el archivo parcial se borra.
        """
        paths = self.prepare(run_id)
        target = paths.inputs / safe_filename(filename)
        written = 0
        try:
            with open(target, "wb") as out:
                while chunk := stream.read(CHUNK_SIZE):
                    written += len(chunk)
                    if written > self.max_upload_bytes:
                        raise UploadTooLargeError(
                            f"El archivo supera el máximo de {self.max_upload_bytes // (1024 * 1024)} MB."
                        )
                    out.write(chunk)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target

    def list_artifacts(self, run_id: uuid.UUID) -> list[ArtifactInfo]:
        """Artefactos que ya existen, en el orden de `ARTIFACTS`."""
        paths = self.paths(run_id)
        found: list[ArtifactInfo] = []
        for spec in ARTIFACTS:
            path = paths.artifacts / spec.filename
            if spec.is_dir:
                if path.is_dir() and any(path.iterdir()):
                    size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
                    found.append(ArtifactInfo(spec, size))
            elif path.is_file():
                found.append(ArtifactInfo(spec, path.stat().st_size))
        return found

    def artifact_file(self, run_id: uuid.UUID, key: str) -> tuple[Path, str] | None:
        """
        Ruta del archivo a descargar y su nombre, o None si no existe.

        El SAF se comprime en `artifacts/saf_output.zip` la primera vez que se pide
        (y otra vez si el directorio cambió después).
        """
        spec = ARTIFACTS_BY_KEY.get(key)
        if spec is None:
            return None
        path = self.paths(run_id).artifacts / spec.filename
        if not spec.is_dir:
            return (path, spec.filename) if path.is_file() else None
        if not path.is_dir() or not any(path.iterdir()):
            return None
        zip_path = path.with_name(f"{spec.filename}.zip")
        newest = max(f.stat().st_mtime for f in path.rglob("*"))
        if not zip_path.is_file() or zip_path.stat().st_mtime < newest:
            tmp_path = zip_path.with_suffix(".zip.tmp")
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for file in sorted(path.rglob("*")):
                    if file.is_file():
                        archive.write(file, file.relative_to(path))
            tmp_path.replace(zip_path)
        return zip_path, f"{spec.filename}.zip"

    def remove_work(self, run_id: uuid.UUID) -> None:
        """Borra los efímeros del run (`work/`)."""
        shutil.rmtree(self.paths(run_id).work, ignore_errors=True)
