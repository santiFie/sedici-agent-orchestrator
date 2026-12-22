"""Endpoints JSON de importaciones masivas: lanzar, cancelar, retomar y descargar artefactos."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import import_flows
from apps.api.deps import client_ip
from apps.api.flows import FlowError
from packages.platform.auth.dependencies import get_current_user, get_db, require_permission
from packages.platform.auth.models import CurrentUser
from packages.platform.rbac.permissions import WORKFLOW_BULK_IMPORT_RUN
from packages.platform.runs.models import RunOut

router = APIRouter(tags=["imports"])


class ArtifactOut(BaseModel):
    key: str
    label: str
    filename: str
    size: int
    url: str


def _http_error(exc: FlowError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


@router.post("/imports", response_model=RunOut, status_code=202)
async def launch_import(
    request: Request,
    source_name: str = Form(),
    dspace_collection: uuid.UUID = Form(),
    repository_csv: UploadFile = File(description="CSV exportado de SEDICI"),
    input_source_type: str = Form(default="csv"),
    source_csv: UploadFile | None = File(default=None, description="CSV de origen (fuente 'csv')"),
    minio_bucket: str | None = Form(default=None),
    minio_prefix: str = Form(default=""),
    enrichment_enabled: bool = Form(default=False),
    umbral_seguro: int = Form(default=10),
    umbral_revision: int = Form(default=30),
    import_exclude_bitstreams: bool = Form(default=True),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission(WORKFLOW_BULK_IMPORT_RUN)),
) -> RunOut:
    """
    Lanza una importación (multipart/form-data). Responde 202: el pipeline corre en el worker-pipeline.

    Los CSV se validan antes de encolar (mismas reglas que el nodo `ValidateInputCSVs`).
    """
    params = {
        "source_name": source_name,
        "input_source_type": input_source_type,
        "dspace_collection": dspace_collection,
        "minio_bucket": minio_bucket or None,
        "minio_prefix": minio_prefix,
        "enrichment_enabled": enrichment_enabled,
        "umbral_seguro": umbral_seguro,
        "umbral_revision": umbral_revision,
        "import_exclude_bitstreams": import_exclude_bitstreams,
    }
    try:
        run = await import_flows.launch_import(
            db, user=user, params=params, source_file=source_csv, repository_file=repository_csv,
            ip=client_ip(request),
        )
    except FlowError as exc:
        raise _http_error(exc) from exc
    return RunOut.model_validate(run, from_attributes=True)


@router.post("/runs/{run_id}/cancel", response_model=RunOut)
async def cancel_import(
    run_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> RunOut:
    """Cancela una importación que está esperando la respuesta de un HITL."""
    try:
        run = await import_flows.cancel_import(db, user=user, run_id=run_id, ip=client_ip(request))
    except FlowError as exc:
        raise _http_error(exc) from exc
    return RunOut.model_validate(run, from_attributes=True)


@router.post("/runs/{run_id}/resume", response_model=RunOut, status_code=202)
async def resume_import(
    run_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> RunOut:
    """«Retomar»: continúa desde el último checkpoint una importación fallida o interrumpida."""
    try:
        run = await import_flows.resume_import(db, user=user, run_id=run_id, ip=client_ip(request))
    except FlowError as exc:
        raise _http_error(exc) from exc
    return RunOut.model_validate(run, from_attributes=True)


@router.get("/runs/{run_id}/artifacts", response_model=list[ArtifactOut])
async def list_artifacts(
    run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)
) -> list[ArtifactOut]:
    """Artefactos descargables que ya generó el run."""
    try:
        found = await import_flows.list_artifacts(db, user, run_id)
    except FlowError as exc:
        raise _http_error(exc) from exc
    return [
        ArtifactOut(
            key=info.spec.key, label=info.spec.label, filename=info.download_name, size=info.size,
            url=f"/api/runs/{run_id}/artifacts/{info.spec.key}",
        )
        for info in found
    ]


@router.get("/runs/{run_id}/artifacts/{key}")
async def download_artifact(
    run_id: uuid.UUID, key: str, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)
) -> FileResponse:
    try:
        path, filename = await import_flows.get_artifact(db, user, run_id, key)
    except FlowError as exc:
        raise _http_error(exc) from exc
    return FileResponse(path, filename=filename)
