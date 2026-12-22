"""Runs de diagnóstico de punta a punta: api → cola → worker → eventos → SSE."""

import json

import httpx
import pytest

pytestmark = pytest.mark.integration


def read_sse(client: httpx.Client, url: str, headers: dict | None = None) -> list[dict]:
    """Lee un stream SSE hasta `event: close` y devuelve los mensajes."""
    messages: list[dict] = []
    current: dict = {}
    with client.stream("GET", url, headers=headers, timeout=60) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            if line == "":
                if current:
                    messages.append(current)
                    if current.get("event") == "close":
                        break
                current = {}
            elif line.startswith(":"):
                continue
            else:
                field, _, value = line.partition(": ")
                current[field] = value
    return messages


def launch(client: httpx.Client, **body) -> str:
    response = client.post("/api/runs/diagnostic", json=body)
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return response.json()["id"]


def test_diagnostic_run_streams_all_events_and_replays_from_cursor(admin):
    run_id = launch(admin, steps=3)

    messages = read_sse(admin, f"/api/runs/{run_id}/events")
    events = [m for m in messages if m.get("event") != "close"]
    ids = [int(m["id"]) for m in events]
    assert ids == sorted(ids) and len(ids) == len(set(ids))
    assert [m["event"] for m in events].count("progress") == 3
    assert json.loads(events[-1]["data"])["payload"]["status"] == "succeeded"
    assert messages[-1] == {"event": "close", "data": "succeeded"}

    # Reconexión: con Last-Event-ID solo llegan los posteriores.
    replay = read_sse(admin, f"/api/runs/{run_id}/events", headers={"Last-Event-ID": str(ids[2])})
    assert [int(m["id"]) for m in replay if "id" in m] == ids[3:]

    detail = admin.get(f"/api/runs/{run_id}").json()
    assert detail["status"] == "succeeded"
    assert detail["finished_at"] is not None


def test_failed_run_reports_the_error(admin):
    run_id = launch(admin, steps=2, fail=True)
    messages = read_sse(admin, f"/api/runs/{run_id}/events")
    assert messages[-1]["data"] == "failed"
    assert any(m.get("event") == "error" for m in messages)
    assert "Falla simulada" in admin.get(f"/api/runs/{run_id}").json()["error"]


def test_users_only_see_their_own_runs(admin, invite_user):
    admin_run = launch(admin, steps=1)
    client, _, _ = invite_user("catalogador")
    own_run = launch(client, steps=1)

    visible = {r["id"] for r in client.get("/api/runs").json()}
    assert own_run in visible and admin_run not in visible
    assert client.get(f"/api/runs/{admin_run}").status_code == 404
    assert client.get(f"/api/runs/{admin_run}/events").status_code == 404
    # El admin tiene runs:view_all.
    assert own_run in {r["id"] for r in admin.get("/api/runs").json()}


def test_launching_requires_permission(invite_user):
    client, _, _ = invite_user("revisor")
    assert client.post("/api/runs/diagnostic", json={"steps": 1}).status_code == 403
