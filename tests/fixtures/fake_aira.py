"""
AIRA simulada sobre `httpx.MockTransport`: el cliente real arma los requests y lee las respuestas.

Valida la entrada como el servicio (un campo desconocido, o una obra sin identificador, es un 422 para
toda la solicitud), así un nodo no puede depender de algo que AIRA rechazaría.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from packages.clients.aira import AiraClient

_METADATA = {
    "title": "", "authors": [], "year": None, "publication_date": None, "document_type": None, "language": None,
    "journal": None, "publisher": None, "volume": None, "issue": None, "pages": None, "abstract": None,
    "subjects": [], "extent": None, "funders": [], "doi": None, "isbn": None, "issn": None,
}
_CANDIDATE = {
    "doi": None, "isbn": None, "openalex_id": None, "title": "", "authors": [], "year": None, "journal": None,
    "type": None, "source": "openalex", "title_score": 0.9, "author_match": True, "year_diff": 0,
}
_ENRICH_FIELDS = {"item_id", "doi", "isbn", "openalex_id", "base_fields"}
_RESOLVE_FIELDS = {"item_id", "title", "authors", "year", "journal"}


def candidate(**values: Any) -> dict[str, Any]:
    """Candidato de `/resolve`, con valores por defecto."""
    return {**_CANDIDATE, **values}


@dataclass
class FakeAira:
    """
    Attributes:
        works:    identificador → `metadata` de la obra (los campos que faltan van vacíos). Con la clave
                  `status`, el estado que devuelve AIRA (`ENRICHED` por defecto).
        resolved: título → respuesta de `/resolve` (`status`, `match`, `candidates`).
        failures: qué responder en lugar del resultado, en orden: un status HTTP, una excepción o
                  None (responder bien). Al agotarse, responde bien.
        reverse:  devuelve los ítems en orden inverso.
        on_request: se llama con cada request, antes de responder.
    """

    works: dict[str, dict[str, Any]] = field(default_factory=dict)
    resolved: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: list[Any] = field(default_factory=list)
    reverse: bool = False
    on_request: Optional[Callable[[list[dict[str, Any]]], None]] = None
    enrich_calls: list[list[dict[str, Any]]] = field(default_factory=list)
    resolve_calls: list[list[dict[str, Any]]] = field(default_factory=list)
    clients: list[AiraClient] = field(default_factory=list)

    def client(self, base_url: str = "http://aira.test") -> AiraClient:
        """Cliente real conectado a esta AIRA. Reemplaza a la fábrica `aira_client`."""
        client = AiraClient(base_url)
        client._session = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        self.clients.append(client)
        return client

    @property
    def closed(self) -> bool:
        """True si se cerraron todos los clientes creados."""
        return bool(self.clients) and all(client._session.is_closed for client in self.clients)

    @property
    def queries(self) -> list[str]:
        """Identificadores consultados en `/enrich`, en orden."""
        return [item.get("doi") or item["isbn"] for call in self.enrich_calls for item in call]

    @property
    def searched(self) -> list[str]:
        """Títulos buscados en `/resolve`, en orden."""
        return [item["title"] for call in self.resolve_calls for item in call]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        items = json.loads(request.content)["items"]
        enrich = request.url.path.endswith("/enrich")
        (self.enrich_calls if enrich else self.resolve_calls).append(items)
        if self.on_request:
            self.on_request(items)
        failure = self.failures.pop(0) if self.failures else None
        if isinstance(failure, BaseException):
            raise failure
        if failure is not None:
            return httpx.Response(failure, json={"detail": "falla simulada"})

        for item in items:
            if set(item) - (_ENRICH_FIELDS if enrich else _RESOLVE_FIELDS):
                return httpx.Response(422, json={"detail": "campo desconocido"})
            if not (item.get("doi") or item.get("isbn") if enrich else item["title"].strip()):
                return httpx.Response(422, json={"detail": "falta el identificador o el título"})
        results = [self._enriched(item) if enrich else self._resolved(item) for item in items]
        return httpx.Response(200, json={"items": results[::-1] if self.reverse else results, "summary": {}})

    def _enriched(self, item: dict[str, Any]) -> dict[str, Any]:
        work = dict(self.works.get(item.get("doi") or item["isbn"], {"status": "NOT_FOUND"}))
        status = work.pop("status", "ENRICHED")
        # Con NOT_FOUND y ERROR, `metadata` repite lo enviado
        sent = {"title": item["base_fields"]["title"], "doi": item.get("doi"), "isbn": item.get("isbn")}
        return {
            "item_id": item["item_id"], "enrichment_status": status, "metadata": {**_METADATA, **sent, **work},
            "sources_matched": ["crossref"] if status in ("ENRICHED", "PARTIAL") else [],
            "sources_failed": ["openalex"] if status in ("PARTIAL", "ERROR") else [],
        }

    def _resolved(self, item: dict[str, Any]) -> dict[str, Any]:
        empty = {"status": "NOT_FOUND", "match": None, "candidates": [], "sources_failed": []}
        return {"item_id": item["item_id"], **empty, **self.resolved.get(item["title"], {})}
