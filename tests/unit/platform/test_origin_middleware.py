"""Protección CSRF: las requests mutantes exigen un Origin (o Referer) permitido."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.middleware import OriginCheckMiddleware, request_origin

pytestmark = pytest.mark.unit

ALLOWED = "http://app.test"


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(OriginCheckMiddleware, allowed_origin=ALLOWED)

    @app.get("/thing")
    def read():
        return {"ok": True}

    @app.post("/thing")
    def write():
        return {"ok": True}

    return TestClient(app)


def test_safe_methods_pass_without_origin(client):
    assert client.get("/thing").status_code == 200


def test_post_without_origin_is_rejected(client):
    response = client.post("/thing")
    assert response.status_code == 403
    assert "CSRF" in response.json()["detail"]


def test_post_from_other_origin_is_rejected(client):
    assert client.post("/thing", headers={"Origin": "https://evil.test"}).status_code == 403


def test_post_with_allowed_origin_passes(client):
    assert client.post("/thing", headers={"Origin": ALLOWED}).status_code == 200


def test_referer_is_used_when_origin_is_missing(client):
    assert client.post("/thing", headers={"Referer": f"{ALLOWED}/runs?x=1"}).status_code == 200
    assert client.post("/thing", headers={"Referer": "https://evil.test/"}).status_code == 403


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({"origin": "http://app.test/"}, "http://app.test"),
        ({"origin": "null", "referer": "http://app.test/a"}, "http://app.test"),
        ({"referer": "not a url"}, None),
        ({}, None),
    ],
)
def test_request_origin(headers, expected):
    assert request_origin(headers) == expected
