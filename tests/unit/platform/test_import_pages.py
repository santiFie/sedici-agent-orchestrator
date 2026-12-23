"""
Páginas de importación y de la bandeja HITL, sin base de datos.

Las vistas que consultan la base se prueban reemplazando el caso de uso
(`apps.api.import_flows`) por uno que devuelve objetos armados en el test.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from apps.api import import_flows
from packages.bulk_import.nodes.dedup_review import manual_csv_fields
from packages.bulk_import.utils.hitl import CodeBlock, HitlOption, HitlRequest, KeyValueBlock, TableBlock
from packages.platform.rbac.permissions import HITL_ERROR_REVIEW, WORKFLOW_BULK_IMPORT_RUN

pytestmark = pytest.mark.unit

# Campos de `provide_manual_csv` (el modelo se arma por ejecución; las copias solo las usa su validador)
ManualCsvFields = manual_csv_fields({"csv_file2": ""}, "csv_file2")

HTML = {"Accept": "text/html"}


def test_import_form_requires_permission(client, login_as, make_user):
    login_as(make_user())
    assert client.get("/imports/new", headers=HTML).status_code == 403

    login_as(make_user(WORKFLOW_BULK_IMPORT_RUN))
    response = client.get("/imports/new", headers=HTML)
    assert response.status_code == 200
    assert 'enctype="multipart/form-data"' in response.text
    assert 'name="repository_csv"' in response.text and 'name="source_csv"' in response.text
    assert 'name="umbral_seguro" value="10"' in response.text


def test_navigation_shows_import_and_inbox_by_permission(client, login_as, make_user):
    login_as(make_user())
    text = client.get("/imports/new", headers=HTML).text
    assert 'href="/approvals"' not in text and 'href="/imports/new"' not in text

    login_as(make_user(WORKFLOW_BULK_IMPORT_RUN, HITL_ERROR_REVIEW))
    text = client.get("/imports/new", headers=HTML).text
    assert 'href="/approvals"' in text and 'href="/imports/new"' in text


def test_api_import_requires_permission(client, login_as, make_user):
    login_as(make_user())
    response = client.post("/api/imports", data={"source_name": "x", "dspace_collection": str(uuid.uuid4())},
                           files={"repository_csv": ("r.csv", b"dc.title\nx\n")})
    assert response.status_code == 403


def _approval_view(can_resolve: bool, status: str = "pending", run_status: str = "waiting_approval"):
    request = HitlRequest(
        kind="error_review",
        node="DedupHumanReview",
        title="Resolver el error de la deduplicación",
        summary="El deduplicador **rechazó** el lote. <b>sin html</b>",
        severity="error",
        evidence=[
            CodeBlock(title="Error del deduplicador", code="Valor de fecha inválido"),
            KeyValueBlock(title="Propuesta", items={"Estrategia": "value_mapping", "Confianza": None}),
            TableBlock(title="Reemplazos", columns=["Actual", "Nuevo"], rows=[["June", "06"]]),
        ],
        options=[
            HitlOption(id="accept_proposal", label="Aplicar la propuesta", intent="primary"),
            HitlOption(id="provide_manual_csv", label="Subir un CSV corregido", fields=ManualCsvFields),
            HitlOption(id="abort", label="Cancelar", intent="destructive"),
        ],
    )
    run_id = uuid.uuid4()
    approval = SimpleNamespace(
        id=uuid.uuid4(), run_id=run_id, kind=request.kind, node=request.node, title=request.title,
        payload=request.to_payload(), status=status, required_permission=HITL_ERROR_REVIEW,
        response={"option_id": "abort", "values": {}} if status == "resolved" else None,
        resolved_at=datetime.now(timezone.utc) if status == "resolved" else None,
        created_at=datetime.now(timezone.utc),
    )
    run = SimpleNamespace(id=run_id, kind="bulk_import", status=run_status, input={"params": {"source_name": "scopus"}})
    return import_flows.ApprovalView(approval=approval, run=run, can_resolve=can_resolve)


def test_hitl_detail_renders_evidence_and_one_form_per_option(client, login_as, make_user, monkeypatch):
    view = _approval_view(can_resolve=True)

    async def fake_get(db, user, approval_id):
        return view

    monkeypatch.setattr(import_flows, "get_visible_approval", fake_get)
    login_as(make_user(HITL_ERROR_REVIEW))
    response = client.get(f"/approvals/{view.approval.id}", headers=HTML)
    text = response.text
    assert response.status_code == 200
    assert "<strong>rechazó</strong>" in text and "<b>sin html</b>" not in text
    assert "Valor de fecha inválido" in text and "<td>June</td>" in text
    assert text.count('name="option_id"') == 3
    # La opción con archivo se envía como multipart y pide el CSV (D9)
    assert 'enctype="multipart/form-data"' in text
    assert 'type="file" name="csv_path"' in text


def test_resolved_hitl_shows_the_response_and_no_forms(client, login_as, make_user, monkeypatch):
    view = _approval_view(can_resolve=False, status="resolved")

    async def fake_get(db, user, approval_id):
        return view

    monkeypatch.setattr(import_flows, "get_visible_approval", fake_get)
    login_as(make_user(HITL_ERROR_REVIEW))
    text = client.get(f"/approvals/{view.approval.id}", headers=HTML).text
    assert 'name="option_id"' not in text
    assert "Opción elegida: <strong>abort</strong>" in text


def test_pending_hitl_message_distinguishes_permission_from_run_status(client, login_as, make_user, monkeypatch):
    view = _approval_view(can_resolve=False, status="pending", run_status="failed")

    async def fake_get(db, user, approval_id):
        return view

    monkeypatch.setattr(import_flows, "get_visible_approval", fake_get)

    login_as(make_user())
    no_perm = client.get(f"/approvals/{view.approval.id}", headers=HTML).text
    assert "No tenés el permiso" in no_perm

    login_as(make_user(HITL_ERROR_REVIEW))
    not_waiting = client.get(f"/approvals/{view.approval.id}", headers=HTML).text
    assert "No tenés el permiso" not in not_waiting
    assert "no está esperando aprobación" in not_waiting


def test_api_resolve_rejects_server_path_for_file_fields(client, login_as, make_user, monkeypatch):
    view = _approval_view(can_resolve=True)

    async def fake_get(db, user, approval_id):
        return view

    monkeypatch.setattr(import_flows, "get_visible_approval", fake_get)
    login_as(make_user(HITL_ERROR_REVIEW))
    response = client.post(
        f"/api/approvals/{view.approval.id}/resolve",
        json={"option_id": "provide_manual_csv", "values": {"csv_path": "/etc/passwd"}},
    )
    assert response.status_code == 422
    assert "requiere subir un archivo" in response.json()["detail"]
