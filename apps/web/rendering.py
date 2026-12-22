"""
Motor de templates Jinja y contexto común de todas las páginas.

Cada página recibe automáticamente:
- `current_user`: el `CurrentUser` de la request (o None).
- `P`: el catálogo de permisos, para mostrar u ocultar opciones con
  `current_user.has_permission(P.ADMIN_USERS_MANAGE)`. Es solo usabilidad:
  la autorización real siempre la aplica el servidor en cada endpoint.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from apps.web.hitl_forms import form_fields, render_markdown
from apps.worker.pipeline_events import RECOVERY_LEVEL_LABELS, RECOVERY_OUTCOME_LABELS
from packages.platform.rbac import permissions as P
from packages.platform.runs.models import RunStatus

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

templates = Jinja2Templates(directory=TEMPLATES_DIR)

STATUS_LABELS = {
    RunStatus.QUEUED: "En cola",
    RunStatus.RUNNING: "Ejecutando",
    RunStatus.WAITING_APPROVAL: "Esperando aprobación",
    RunStatus.SUCCEEDED: "Completado",
    RunStatus.FAILED: "Fallido",
    RunStatus.CANCELLED: "Cancelado",
    RunStatus.INTERRUPTED: "Interrumpido",
}


def format_datetime(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone().strftime("%d/%m/%Y %H:%M:%S")


def status_label(status: str) -> str:
    try:
        return STATUS_LABELS[RunStatus(status)]
    except ValueError:
        return status


templates.env.filters["dt"] = format_datetime
templates.env.filters["status_label"] = status_label
APPROVAL_STATUS_LABELS = {
    "pending": "Pendiente",
    "resolved": "Resuelta",
    "cancelled": "Cancelada",
    "superseded": "Reemplazada",
}

templates.env.filters["approval_status_label"] = lambda s: APPROVAL_STATUS_LABELS.get(s, s)
templates.env.filters["md"] = render_markdown
templates.env.filters["filesize"] = lambda n: f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, n // 1024)} KB"
# Eventos `recovery` de la bitácora (spec 015): las mismas etiquetas que arma el worker
templates.env.filters["recovery_level_label"] = lambda level: RECOVERY_LEVEL_LABELS.get(level, f"Nivel {level}")
templates.env.filters["recovery_outcome_label"] = lambda outcome: RECOVERY_OUTCOME_LABELS.get(outcome, outcome)
templates.env.globals["P"] = P
templates.env.globals["form_fields"] = form_fields


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    ctx = {"current_user": getattr(request.state, "current_user", None), **(context or {})}
    return templates.TemplateResponse(request, name, ctx, status_code=status_code, headers=headers)


def render_fragment(name: str, **context: Any) -> str:
    """Renderiza un parcial a string (lo usa el stream SSE de la vista de runs)."""
    return templates.get_template(name).render(**context)
