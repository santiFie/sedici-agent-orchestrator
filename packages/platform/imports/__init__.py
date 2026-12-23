"""
Contrato de un run de importación masiva (`kind = "bulk_import"`).

Lo comparten la api (que valida los parámetros y guarda los archivos) y el
worker-pipeline (que arma el input del grafo). No importa `packages.bulk_import`: la api corre
en la imagen 1.

`run.input` guarda los parámetros del formulario y los nombres de los archivos
subidos, no rutas absolutas:

    {"params": {...ImportParams...},
     "files": {"source_csv": "source.csv", "repository_csv": "sedici_export.csv"}}
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.platform.artifacts import RunPaths

BULK_IMPORT_KIND = "bulk_import"

# Nodo con efectos externos no idempotentes: si un run muere adentro, «Retomar»
# lanzaría una segunda importación (N4). Hay que verificar en DSpace a mano.
NON_RESUMABLE_NODES = frozenset({"ImportToDspace"})
NON_RESUMABLE_MESSAGE = (
    "El run se interrumpió durante la importación a DSpace. No se puede retomar: "
    "DSpace pudo haber importado ítems. Verificá en DSpace qué se importó antes de lanzar otra importación."
)


def orphan_outcome(status: str, current_node: str | None, *, has_queued_job: bool) -> tuple[str, bool] | None:
    """
    Qué hacer con el run de un job colgado (D14-C): `(mensaje, resumable)` o None si no se toca.

    - `running`: el worker murió en medio del tramo. Se retoma salvo que haya
      muerto dentro de un nodo no idempotente (N4).
    - `queued` sin otro job en cola: el worker tomó el job y murió antes de
      marcar el run como `running` (el tramo no llegó a empezar). Sin esto el
      run quedaría en `queued` para siempre, sin job que lo ejecute.
    - `queued` con otro job en cola: el job colgado es uno viejo (por ejemplo,
      el worker murió después de dejar el run en pausa y alguien ya respondió).
      El job nuevo va a correr cuando se libere el lock: no se toca.
    - Cualquier otro estado: el run ya está cerrado o en pausa.
    """
    if status == "running":
        message = f"El worker del pipeline dejó de responder durante el nodo {current_node or '(desconocido)'}."
        if current_node in NON_RESUMABLE_NODES:
            return f"{message}\n{NON_RESUMABLE_MESSAGE}", False
        return message, True
    if status == "queued" and not has_queued_job:
        return "El worker del pipeline tomó el job pero dejó de responder antes de empezar el tramo.", True
    return None


class ImportParams(BaseModel):
    """Parámetros del formulario de importación (decisión D15)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    input_source_type: Literal["csv", "pdf_minio"] = "csv"
    dspace_collection: uuid.UUID
    minio_bucket: str | None = None
    minio_prefix: str = ""
    enrichment_enabled: bool = False
    umbral_seguro: int = Field(default=10, ge=0, le=100)
    umbral_revision: int = Field(default=30, ge=0, le=100)
    import_exclude_bitstreams: bool = True

    @model_validator(mode="after")
    def _check_source(self) -> "ImportParams":
        if self.input_source_type == "pdf_minio" and not self.minio_bucket:
            raise ValueError("Con la fuente 'pdf_minio' hay que indicar el bucket de MinIO.")
        if self.umbral_seguro > self.umbral_revision:
            raise ValueError("El umbral seguro no puede ser mayor que el umbral de revisión.")
        return self


def build_graph_input(run_input: dict[str, Any], paths: RunPaths) -> dict[str, Any]:
    """
    Estado inicial del grafo para un run.

    `workspace_dir` apunta a `work/` (efímeros) y los artefactos descargables
    van directo a `artifacts/` (N3): así se pueden bajar incluso durante una
    pausa HITL (por ejemplo, revisar el CSV listo antes de aprobar).
    """
    params = ImportParams.model_validate(run_input["params"])
    files = run_input.get("files", {})
    state: dict[str, Any] = {
        "messages": [],
        "source_name": params.source_name,
        "input_source_type": params.input_source_type,
        "dspace_collection": str(params.dspace_collection),
        "repository_csv_path": str(paths.inputs / files["repository_csv"]),
        "enrichment_enabled": params.enrichment_enabled,
        "umbral_seguro": params.umbral_seguro,
        "umbral_revision": params.umbral_revision,
        "import_exclude_bitstreams": params.import_exclude_bitstreams,
        "workspace_dir": str(paths.work),
        "dedup_output_csv_path": str(paths.artifact("dedup")),
        "pending_to_review_csv_path": str(paths.artifact("pending")),
        "sedici_ready_csv_path": str(paths.artifact("sedici_ready")),
        "saf_output_path": str(paths.artifact("saf")),
        "import_mapfile_path": str(paths.artifact("mapfile")),
    }
    if params.input_source_type == "csv":
        state["source_csv_path"] = str(paths.inputs / files["source_csv"])
    else:
        state["source_csv_path"] = ""
        state["minio_bucket"] = params.minio_bucket
        state["minio_prefix"] = params.minio_prefix
    return state


def classify_final_state(values: dict[str, Any]) -> tuple[str, str | None, dict[str, Any]]:
    """
    Traduce el estado final del grafo a (estado del run, mensaje, resultado) (D13).

    - Sin finalización y `completed`        → succeeded
    - Finalización `empty_batch`            → succeeded, «nada para importar»
    - Finalización `human_abort`            → cancelled
    - Cualquier otra (fatal, errores, ...)  → failed (no se retoma: el grafo llegó a END)
    """
    termination = values.get("termination") or None
    status = values.get("pipeline_status")
    if termination:
        kind = termination.get("kind")
        message = termination.get("message") or termination.get("code") or "El pipeline se detuvo."
        detail = {key: termination.get(key) for key in ("kind", "code", "phase", "node")}
        if kind == "empty_batch":
            return "succeeded", None, {"outcome": "empty_batch", "message": message, **detail}
        if kind == "human_abort":
            return "cancelled", message, {"outcome": "human_abort", **detail}
        return "failed", message, {"outcome": "fatal", **detail}
    if status == "completed":
        return "succeeded", None, {"outcome": "completed"}
    return "failed", f"El pipeline terminó con estado '{status}'.", {"outcome": "unknown"}
