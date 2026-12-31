"""
DSpace simulado a nivel de la sesión HTTP, para los tests de `DSpaceClient` y `SafImporter`.

Se monta en `client.session`: corre todo el código del cliente y no sale ningún pedido a la red.
Cada paso responde bien por defecto. `script[paso]` lista lo que tiene que pasar en los próximos
pedidos de ese paso: un status, una excepción, un `(status, cuerpo)` o una función.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any

import requests
from requests.adapters import BaseAdapter

from packages.clients.dspace import DSpaceClient

BASE_URL = "http://dspace.test/server"
PASSWORD = "secreto"
MAPFILE = "item_000 10915/1\nitem_001 10915/2\n"
_FILES = {
    "_embedded": {"files": [
        {"type": kind, "name": f"{kind}.txt",
         "_links": {"content": {"href": f"http://publico.test/server/api/core/bitstreams/{kind}/content"}}}
        for kind in ("log", "mapfile")
    ]}
}
_ROUTES = [
    ("status", "GET", r"/api/authn/status$"),
    ("login", "POST", r"/api/authn/login$"),
    ("collection", "GET", r"/api/core/collections/"),
    ("launch", "POST", r"/api/system/scripts/[\w-]+/processes$"),
    ("files", "GET", r"/api/system/processes/\d+/files$"),
    ("process", "GET", r"/api/system/processes/\d+$"),
    ("mapfile", "GET", r"/bitstreams/mapfile/"),
    ("log", "GET", r"/bitstreams/log/"),
]


class ProcessDied(BaseException):
    """El worker murió en ese pedido: no es `Exception`, así que ningún `except` del código la atiende."""


class FakeDSpaceServer(BaseAdapter):

    def __init__(self) -> None:
        super().__init__()
        self.script: dict[str, list[Any]] = defaultdict(list)
        self.calls: list[str] = []
        self.requests: list[requests.PreparedRequest] = []
        self.timeouts: list[tuple[str, Any]] = []
        self.launches: list[bytes] = []  # pedidos de lanzamiento que DSpace pudo haber procesado
        self.process_status = "COMPLETED"
        self.collections: set[str] | None = None  # None: existe cualquiera

    @property
    def dry_runs(self) -> list[bool]:
        """Por cada lanzamiento pedido, aceptado o no: True si es una prueba en seco (`-v`)."""
        return [b'"-v"' in request.body for request in self._sent("launch")]

    @property
    def fetched_collections(self) -> list[str]:
        return [request.url.rsplit("/", 1)[-1] for request in self._sent("collection")]

    def _sent(self, step: str) -> list[requests.PreparedRequest]:
        return [request for name, request in zip(self.calls, self.requests) if name == step]

    def client(self) -> DSpaceClient:
        client = DSpaceClient(BASE_URL, "admin@test", PASSWORD)
        client.session.mount("http://", self)
        return client

    def close(self) -> None:
        pass

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        path = request.url.split("?")[0]
        step = next(
            (name for name, method, pattern in _ROUTES if method == request.method and re.search(pattern, path)),
            "other",
        )
        self.calls.append(step)
        self.requests.append(request)
        self.timeouts.append((step, timeout))
        outcome = self.script[step].pop(0) if self.script[step] else None
        if callable(outcome) and not isinstance(outcome, type):
            outcome = outcome()
        status = outcome[0] if isinstance(outcome, tuple) else outcome
        # Un 4XX es un rechazo seguro. En cualquier otro caso DSpace pudo haber creado el proceso
        if step == "launch" and not (isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)):
            self.launches.append(request.body)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, tuple):
            return self._respond(request, *outcome)
        if isinstance(outcome, int):
            return self._respond(request, outcome, f"error {outcome}")
        if step == "login" and f"password={PASSWORD}" not in request.body:
            return self._respond(request, 401)
        if step == "collection" and self.collections is not None and path.rsplit("/", 1)[-1] not in self.collections:
            return self._respond(request, 404)
        return self._respond(request, 200, *self._default(step))

    def _default(self, step: str) -> tuple[Any, dict[str, str]]:
        if step == "status":
            return "", {"DSPACE-XSRF-TOKEN": "csrf-1"}
        if step == "login":
            return "", {"Authorization": "Bearer jwt-1"}
        if step == "launch":
            return {"processId": 42, "processStatus": "SCHEDULED"}, {}
        if step == "process":
            return {"processId": 42, "processStatus": self.process_status}, {}
        if step == "files":
            return _FILES, {}
        if step == "mapfile":
            return MAPFILE, {}
        if step == "log":
            return "\n".join(f"línea {n}" for n in range(1, 31)), {}
        return {"ok": True}, {}

    @staticmethod
    def _respond(request, status: int, body: Any = "", headers: dict[str, str] | None = None) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        if isinstance(body, (dict, list)):
            response.headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        response.headers.update(headers or {})
        response._content = body.encode()
        return response
