"""Endpoints JSON de la bandeja HITL: listar, ver y resolver solicitudes."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import import_flows
from apps.api.deps import client_ip
from apps.api.flows import FlowError
from packages.platform.auth.dependencies import get_current_user, get_db
from packages.platform.auth.models import CurrentUser
from packages.platform.runs.models import RunOut

router = APIRouter(prefix="/approvals", tags=["approvals"])


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    kind: str
    node: str
    title: str
    status: str
    required_permission: str
    created_at: datetime
    resolved_at: datetime | None


class ApprovalDetailOut(ApprovalOut):
    payload: dict[str, Any]
    response: dict[str, Any] | None
    can_resolve: bool


class ResolveIn(BaseModel):
    """Respuesta al HITL: mismo contrato que `HitlResponse` de packages/bulk_import/utils/hitl.py."""

    option_id: str
    values: dict[str, Any] = Field(default_factory=dict)


def _http_error(exc: FlowError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


@router.get("", response_model=list[ApprovalOut])
async def list_inbox(db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)) -> list[ApprovalOut]:
    """Solicitudes pendientes que el usuario puede resolver."""
    return [ApprovalOut.model_validate(a) for a, _ in await import_flows.list_inbox(db, user)]


@router.get("/{approval_id}", response_model=ApprovalDetailOut)
async def get_approval(
    approval_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: CurrentUser = Depends(get_current_user)
) -> ApprovalDetailOut:
    """Solicitud completa, con el `HitlRequest` (evidencia y opciones) en `payload`."""
    try:
        view = await import_flows.get_visible_approval(db, user, approval_id)
    except FlowError as exc:
        raise _http_error(exc) from exc
    return ApprovalDetailOut(
        **ApprovalOut.model_validate(view.approval).model_dump(),
        payload=view.approval.payload,
        response=view.approval.response,
        can_resolve=view.can_resolve,
    )


@router.post("/{approval_id}/resolve", response_model=RunOut, status_code=202)
async def resolve_approval(
    approval_id: uuid.UUID,
    body: ResolveIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> RunOut:
    """
    Responde la solicitud y encola la reanudación del grafo.

    Las opciones con campos de archivo (`format: file-path`) no aceptan rutas
    del servidor por la API JSON (devuelven `422`) y deben resolverse desde la
    web subiendo el archivo.
    """
    try:
        run = await import_flows.resolve_approval(
            db, user=user, approval_id=approval_id, option_id=body.option_id, values=body.values,
            ip=client_ip(request),
        )
    except FlowError as exc:
        raise _http_error(exc) from exc
    return RunOut.model_validate(run, from_attributes=True)
