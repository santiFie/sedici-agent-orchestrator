"""Importaciones: formulario de lanzamiento, cancelar y retomar desde el detalle del run."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import import_flows
from apps.api.deps import client_ip
from apps.api.flows import FlowError
from apps.web.rendering import render
from apps.web.views.common import redirect
from packages.platform.auth.dependencies import get_current_user, get_db, require_permission
from packages.platform.auth.models import CurrentUser
from packages.platform.imports import ImportParams
from packages.platform.rbac.permissions import WORKFLOW_BULK_IMPORT_RUN

router = APIRouter()

DEFAULTS = {
    name: f.default
    for name, f in ImportParams.model_fields.items()
    if name in ("input_source_type", "umbral_seguro", "umbral_revision", "minio_prefix")
}


@router.get("/imports/new", name="import_new")
async def import_new(request: Request, user: CurrentUser = Depends(require_permission(WORKFLOW_BULK_IMPORT_RUN))) -> Response:
    return render(request, "imports/new.html", {"form": DEFAULTS})


@router.post("/imports")
async def launch_import(
    request: Request,
    source_name: str = Form(""),
    input_source_type: str = Form("csv"),
    dspace_collection: str = Form(""),
    minio_bucket: str = Form(""),
    minio_prefix: str = Form(""),
    enrichment_enabled: bool = Form(False),
    umbral_seguro: str = Form("10"),
    umbral_revision: str = Form("30"),
    include_bitstreams: bool = Form(False),
    source_csv: UploadFile | None = File(None),
    repository_csv: UploadFile | None = File(None),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission(WORKFLOW_BULK_IMPORT_RUN)),
) -> Response:
    form = {
        "source_name": source_name,
        "input_source_type": input_source_type,
        "dspace_collection": dspace_collection,
        "minio_bucket": minio_bucket,
        "minio_prefix": minio_prefix,
        "enrichment_enabled": enrichment_enabled,
        "umbral_seguro": umbral_seguro,
        "umbral_revision": umbral_revision,
        "include_bitstreams": include_bitstreams,
    }
    params = {
        **{k: v for k, v in form.items() if k != "include_bitstreams"},
        "minio_bucket": minio_bucket or None,
        "import_exclude_bitstreams": not include_bitstreams,
    }
    try:
        run = await import_flows.launch_import(
            db, user=user, params=params, source_file=source_csv, repository_file=repository_csv,
            ip=client_ip(request),
        )
    except FlowError as exc:
        # Los archivos no se pueden volver a precargar: el navegador los pide de nuevo.
        return render(request, "imports/new.html", {"form": form, "error": exc.message}, status_code=exc.status_code)
    return redirect(request, f"/runs/{run.id}")


@router.post("/runs/{run_id}/cancel")
async def cancel_import(
    run_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    try:
        await import_flows.cancel_import(db, user=user, run_id=run_id, ip=client_ip(request))
    except FlowError as exc:
        return render(request, "errors/error.html", {"message": exc.message}, status_code=exc.status_code)
    return redirect(request, f"/runs/{run_id}")


@router.post("/runs/{run_id}/resume")
async def resume_import(
    run_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Response:
    try:
        await import_flows.resume_import(db, user=user, run_id=run_id, ip=client_ip(request))
    except FlowError as exc:
        return render(request, "errors/error.html", {"message": exc.message}, status_code=exc.status_code)
    return redirect(request, f"/runs/{run_id}")
