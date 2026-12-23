"""
Casos de uso de importaciones masivas y de la bandeja HITL.

Mismo patrón que `apps/api/flows.py`: validan, ejecutan los servicios de
`packages.platform`, registran la auditoría y hacen `commit()`. Los usan la API
JSON (`apps/api/routes/imports.py`, `approvals.py`) y las páginas web.

La api corre en la imagen 1: acá no se importa `packages.bulk_import`. El pipeline se encola
por nombre y lo ejecuta el worker-pipeline.
"""

from __future__ import annotations

import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.flows import FlowError, can_view_run, get_visible_run
from packages.csv_rules import check_repository_csv, check_source_csv
from packages.platform.approvals import service as approvals
from packages.platform.approvals.models import ApprovalStatus
from packages.platform.artifacts import ArtifactInfo, ArtifactStore, UploadTooLargeError
from packages.platform.audit import service as audit
from packages.platform.auth.models import CurrentUser
from packages.platform.db.models import ApprovalRequest, Run
from packages.platform.imports import BULK_IMPORT_KIND, ImportParams
from packages.platform.queue import (
    BULK_IMPORT_QUEUE,
    BULK_IMPORT_RESUME_TASK,
    BULK_IMPORT_START_TASK,
    queue_app,
)
from packages.platform.rbac.permissions import RUNS_VIEW_ALL, WORKFLOW_BULK_IMPORT_RUN
from packages.platform.runs import service as runs
from packages.platform.runs.models import RunStatus

SOURCE_CSV_NAME = "source.csv"
REPOSITORY_CSV_NAME = "sedici_export.csv"

# Formato que marca un campo de HITL como archivo (json_schema_extra en packages.bulk_import).
FILE_PATH_FORMAT = "file-path"


class Upload(Protocol):
    """Lo mínimo de un archivo subido (cumple `fastapi.UploadFile`)."""

    filename: str | None
    file: BinaryIO


def _has_file(upload: Upload | None) -> bool:
    return upload is not None and bool(upload.filename)


def _store() -> ArtifactStore:
    return ArtifactStore()


async def _defer(task: str, run: Run, **kwargs: Any) -> None:
    # `lock`: nunca corren a la vez dos tramos del mismo run.
    await queue_app.configure_task(task, queue=BULK_IMPORT_QUEUE, lock=f"run:{run.id}").defer_async(
        run_id=str(run.id), **kwargs
    )


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        field = ".".join(str(p) for p in error["loc"])
        message = str(error["msg"]).removeprefix("Value error, ")
        parts.append(f"{field}: {message}" if field else message)
    return "; ".join(parts)


# ─── Lanzar una importación ───────────────────────────────────────────────────


async def launch_import(
    db: AsyncSession,
    *,
    user: CurrentUser,
    params: dict[str, Any],
    source_file: Upload | None,
    repository_file: Upload | None,
    ip: str | None = None,
) -> Run:
    """
    Valida el formulario y los archivos, crea el run y encola su primer tramo.

    Los CSV pasan por las mismas reglas que el nodo `ValidateInputCSVs` del
    pipeline (packages/csv_rules), para dar el error antes de encolar (N2).
    """
    try:
        parsed = ImportParams.model_validate(params)
    except ValidationError as exc:
        raise FlowError(_validation_message(exc), 422) from exc
    if not _has_file(repository_file):
        raise FlowError("Adjuntá el CSV exportado de SEDICI.", 422)
    if parsed.input_source_type == "csv" and not _has_file(source_file):
        raise FlowError("Con la fuente 'csv' hay que adjuntar el CSV de origen.", 422)

    store = _store()
    run = await runs.create_run(db, kind=BULK_IMPORT_KIND, created_by=user.id)
    files: dict[str, str] = {"repository_csv": REPOSITORY_CSV_NAME}
    original_names: dict[str, str] = {"repository_csv": repository_file.filename or ""}  # type: ignore[union-attr]
    try:
        repo_path = store.save_input(run.id, REPOSITORY_CSV_NAME, repository_file.file)  # type: ignore[union-attr]
        errors = check_repository_csv(str(repo_path))
        if parsed.input_source_type == "csv":
            source_path = store.save_input(run.id, SOURCE_CSV_NAME, source_file.file)  # type: ignore[union-attr]
            files["source_csv"] = SOURCE_CSV_NAME
            original_names["source_csv"] = source_file.filename or ""  # type: ignore[union-attr]
            errors = check_source_csv(str(source_path)) + errors
    except UploadTooLargeError as exc:
        await db.rollback()
        shutil.rmtree(store.paths(run.id).root, ignore_errors=True)
        raise FlowError(str(exc), 413) from exc
    if errors:
        await db.rollback()
        shutil.rmtree(store.paths(run.id).root, ignore_errors=True)
        raise FlowError(" ".join(errors), 422)

    run.input = {
        "params": parsed.model_dump(mode="json"),
        "files": files,
        "original_names": original_names,
    }
    run.thread_id = str(run.id)
    await audit.record(
        db, "imports.launched", actor_id=user.id, target=str(run.id),
        data={"source_name": parsed.source_name, "input_source_type": parsed.input_source_type},
        ip_address=ip,
    )
    await db.commit()

    try:
        await _defer(BULK_IMPORT_START_TASK, run, user_id=str(user.id))
    except Exception as exc:
        await runs.fail_run(db, run, f"No se pudo encolar el job: {exc}")
        await db.commit()
        raise FlowError("No se pudo encolar la importación.", 503) from exc
    return run


# ─── Bandeja HITL ─────────────────────────────────────────────────────────────


def _runs_filter(user: CurrentUser) -> uuid.UUID | None:
    return None if user.has_permission(RUNS_VIEW_ALL) else user.id


async def list_inbox(db: AsyncSession, user: CurrentUser) -> list[tuple[ApprovalRequest, Run]]:
    """Pendientes que el usuario puede resolver: tiene el permiso del HITL y puede ver el run (D6.3)."""
    return await approvals.list_pending(db, permissions=user.permissions, created_by=_runs_filter(user))


@dataclass(frozen=True)
class ApprovalView:
    approval: ApprovalRequest
    run: Run
    can_resolve: bool


async def get_visible_approval(db: AsyncSession, user: CurrentUser, approval_id: uuid.UUID) -> ApprovalView:
    approval = await approvals.get(db, approval_id)
    if approval is None:
        raise FlowError("Solicitud no encontrada.", 404)
    run = await runs.get_run(db, approval.run_id)
    if run is None or not can_view_run(user, run):
        raise FlowError("Solicitud no encontrada.", 404)
    can_resolve = (
        approval.status == ApprovalStatus.PENDING
        and user.has_permission(approval.required_permission)
        and run.status == RunStatus.WAITING_APPROVAL
    )
    return ApprovalView(approval=approval, run=run, can_resolve=can_resolve)


def _option(payload: dict[str, Any], option_id: str) -> dict[str, Any] | None:
    return next((o for o in payload.get("options", []) if o.get("id") == option_id), None)


def file_fields(schema: dict[str, Any] | None) -> list[str]:
    """Campos de una opción que se completan subiendo un archivo."""
    if not schema:
        return []
    return [name for name, prop in schema.get("properties", {}).items() if prop.get("format") == FILE_PATH_FORMAT]


def coerce_form_values(schema: dict[str, Any] | None, raw: dict[str, str]) -> dict[str, Any]:
    """
    Convierte los valores de un formulario HTML (todo string) a los tipos del schema.

    Un campo vacío y opcional se omite; uno vacío y obligatorio queda como "" y
    lo rechaza la validación.
    """
    if not schema:
        return {}
    required = set(schema.get("required", []))
    values: dict[str, Any] = {}
    for name, prop in schema.get("properties", {}).items():
        if prop.get("format") == FILE_PATH_FORMAT:
            continue
        kind = prop.get("type")
        text = raw.get(name)
        if kind == "boolean":
            values[name] = text in ("on", "true", "1")
            continue
        if text is None or text.strip() == "":
            if name in required:
                values[name] = ""
            continue
        text = text.strip()
        if kind == "integer":
            try:
                values[name] = int(text)
            except ValueError:
                values[name] = text
        elif kind == "number":
            try:
                values[name] = float(text)
            except ValueError:
                values[name] = text
        else:
            values[name] = text
    return values


def validate_values(schema: dict[str, Any] | None, values: dict[str, Any]) -> list[str]:
    """Valida los campos contra el JSON Schema de la opción (D7). El grafo vuelve a validar."""
    if not schema:
        return ["Esta opción no lleva campos."] if values else []
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    messages = []
    for error in sorted(validator.iter_errors(values), key=lambda e: list(e.path)):
        field = ".".join(str(p) for p in error.path)
        title = schema.get("properties", {}).get(field, {}).get("title", field)
        messages.append(f"{title}: {error.message}" if field else error.message)
    return messages


async def resolve_approval(
    db: AsyncSession,
    *,
    user: CurrentUser,
    approval_id: uuid.UUID,
    option_id: str,
    values: dict[str, Any],
    files: dict[str, Upload] | None = None,
    ip: str | None = None,
) -> Run:
    """
    Responde un HITL y encola la reanudación del grafo.

    Los campos de archivo (`format: file-path`, D9) se guardan en `inputs/` del
    run y la respuesta lleva su ruta, que el worker-pipeline ve en el mismo
    volumen.
    """
    view = await get_visible_approval(db, user, approval_id)
    approval, run = view.approval, view.run
    if approval.status != ApprovalStatus.PENDING:
        raise FlowError("Esta solicitud ya no está pendiente.", 409)
    if not user.has_permission(approval.required_permission):
        raise FlowError("No tenés permiso para resolver este tipo de solicitud.", 403)
    if run.status != RunStatus.WAITING_APPROVAL:
        raise FlowError("El run no está esperando una respuesta.", 409)

    option = _option(approval.payload, option_id)
    if option is None:
        raise FlowError("La opción elegida no existe.", 400)
    schema = option.get("fields_schema")
    values = dict(values)

    saved: list[Path] = []
    store = _store()
    try:
        for field in file_fields(schema):
            upload = (files or {}).get(field)
            if not _has_file(upload):
                if field in values:
                    raise FlowError(
                        f"El campo '{field}' requiere subir un archivo; no se aceptan rutas del servidor.",
                        422,
                    )
                continue
            target = store.save_input(run.id, f"hitl_{approval.id.hex[:8]}_{field}.csv", upload.file)  # type: ignore[union-attr]
            saved.append(target)
            values[field] = str(target)
    except UploadTooLargeError as exc:
        for path in saved:
            path.unlink(missing_ok=True)
        raise FlowError(str(exc), 413) from exc
    except FlowError:
        for path in saved:
            path.unlink(missing_ok=True)
        raise

    if errors := validate_values(schema, values):
        for path in saved:
            path.unlink(missing_ok=True)
        raise FlowError(" ".join(errors), 422)

    response = {"option_id": option_id, "values": values}
    # Se bloquea la fila del run recién acá (después de guardar los archivos) y se
    # vuelve a mirar su estado: si alguien lo canceló mientras tanto, no se reanuda.
    run = await _lock_run(db, run)
    if run.status != RunStatus.WAITING_APPROVAL:
        for path in saved:
            path.unlink(missing_ok=True)
        raise FlowError("El run no está esperando una respuesta.", 409)
    if not await approvals.resolve(db, approval, resolved_by=user.id, response=response):
        for path in saved:
            path.unlink(missing_ok=True)
        raise FlowError("Otra persona respondió esta solicitud antes.", 409)
    await runs.requeue(db, run, reason=f"HITL {approval.kind} resuelto")
    await audit.record(
        db, "hitl.resolved", actor_id=user.id, target=str(approval.id),
        data={"run_id": str(run.id), "kind": approval.kind, "option_id": option_id},
        ip_address=ip,
    )
    await db.commit()

    try:
        await _defer(BULK_IMPORT_RESUME_TASK, run, user_id=str(user.id), resume={approval.interrupt_id: response})
    except Exception as exc:
        await runs.fail_run(db, run, f"No se pudo encolar la reanudación: {exc}", resumable=True)
        await db.commit()
        raise FlowError("No se pudo encolar la reanudación.", 503) from exc
    return run


# ─── Cancelar, retomar y artefactos ───────────────────────────────────────────


async def _lock_run(db: AsyncSession, run: Run) -> Run:
    """
    Vuelve a leer el run con la fila bloqueada (`SELECT ... FOR UPDATE`) hasta el commit.

    Cancelar, responder un HITL y «Retomar» cambian el estado del run según el
    estado que leen: con la fila bloqueada, dos acciones a la vez sobre el mismo
    run se ejecutan una después de la otra y la segunda ve el estado que dejó la
    primera (por ejemplo, no se reanuda un run que otra persona acaba de cancelar).
    """
    locked = await runs.get_run_for_update(db, run.id)
    if locked is None:
        raise FlowError("Run no encontrado.", 404)
    return locked


async def _get_manageable_import(db: AsyncSession, user: CurrentUser, run_id: uuid.UUID) -> Run:
    run = await get_visible_run(db, user, run_id)
    if run.kind != BULK_IMPORT_KIND:
        raise FlowError("Solo se pueden cancelar o retomar importaciones.", 400)
    if not user.has_permission(WORKFLOW_BULK_IMPORT_RUN):
        raise FlowError("No tenés permiso para gestionar importaciones.", 403)
    return await _lock_run(db, run)


async def cancel_import(db: AsyncSession, *, user: CurrentUser, run_id: uuid.UUID, ip: str | None = None) -> Run:
    """Cancela un run en pausa (D13.1): sus solicitudes pendientes y el run pasan a `cancelled`."""
    run = await _get_manageable_import(db, user, run_id)
    if run.status != RunStatus.WAITING_APPROVAL:
        raise FlowError("Solo se puede cancelar una importación que está esperando una respuesta.", 409)
    await approvals.cancel_for_run(db, run.id)
    await runs.cancel_run(db, run, f"Importación cancelada desde la web por {user.email}.")
    await audit.record(db, "imports.cancelled", actor_id=user.id, target=str(run.id), ip_address=ip)
    await db.commit()
    _store().remove_work(run.id)
    return run


async def resume_import(db: AsyncSession, *, user: CurrentUser, run_id: uuid.UUID, ip: str | None = None) -> Run:
    """«Retomar» (D14): vuelve a ejecutar desde el último checkpoint un run fallido o interrumpido."""
    run = await _get_manageable_import(db, user, run_id)
    if run.status not in (RunStatus.FAILED, RunStatus.INTERRUPTED) or not run.resumable:
        raise FlowError("Esta importación no se puede retomar.", 409)
    await runs.requeue(db, run, reason="Retomar")
    await audit.record(db, "imports.resumed", actor_id=user.id, target=str(run.id), ip_address=ip)
    await db.commit()
    try:
        await _defer(BULK_IMPORT_RESUME_TASK, run, user_id=str(user.id), resume=None)
    except Exception as exc:
        await runs.fail_run(db, run, f"No se pudo encolar: {exc}", resumable=True)
        await db.commit()
        raise FlowError("No se pudo encolar la importación.", 503) from exc
    return run


async def list_artifacts(db: AsyncSession, user: CurrentUser, run_id: uuid.UUID) -> list[ArtifactInfo]:
    run = await get_visible_run(db, user, run_id)
    return _store().list_artifacts(run.id)


async def get_artifact(db: AsyncSession, user: CurrentUser, run_id: uuid.UUID, key: str) -> tuple[Path, str]:
    run = await get_visible_run(db, user, run_id)
    found = _store().artifact_file(run.id, key)
    if found is None:
        raise FlowError("Artefacto no encontrado.", 404)
    return found
