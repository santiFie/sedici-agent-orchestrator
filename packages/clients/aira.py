"""
Cliente de AIRA, el servicio que identifica obras y completa sus metadatos (spec 019).

Dos piezas:
  - `AiraClient`: un método por endpoint y un request por llamada. Traduce el protocolo a
    `packages.clients.errors` y comprueba que la respuesta corresponda a lo pedido.
  - `AiraEnricher`: recibe registros, arma las tandas y devuelve un resultado por registro. No conoce
    CSV, columnas ni archivos.

**Los dos endpoints no son igual de confiables**, y por eso devuelven tipos distintos:

| Endpoint   | Busca por  | Resultado           | Uso                                                 |
|------------|------------|---------------------|-----------------------------------------------------|
| `/enrich`  | DOI o ISBN | `ConfirmedMetadata` | Se puede escribir en los metadatos                  |
| `/resolve` | título     | `MatchSuggestion`   | Solo para que lo evalúe un revisor, aun si coincide |

AIRA no tiene autenticación ni jobs, y repetir una solicitud no tiene efectos secundarios. Las fallas
de los catálogos que consulta no son errores HTTP: llegan en el estado de cada obra.

El contrato completo está en `docs/guia-cliente-aira.md`, en el repositorio de AIRA.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, ClassVar, Iterator, Literal, Optional, Sequence, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from packages.clients.errors import ProtocolMismatch, ServiceNotConfigured
from packages.clients.http import error_for_response, network_errors

# Medido con 300 obras reales por endpoint: 14 a 16 s por tanda en `/enrich` y 71 a 98 s en `/resolve`.
# La espera es más larga porque un catálogo que no responde puede sumar unos 30 s por obra.
ENRICH_BATCH_SIZE = 50
RESOLVE_BATCH_SIZE = 25
DEFAULT_TIMEOUT = 300.0
_CONNECT_TIMEOUT = 5.0


# ----------------------------------------------------------------------
# Contrato HTTP: entrada
# ----------------------------------------------------------------------

class _RequestModel(BaseModel):
    """AIRA rechaza la solicitud completa (422) si una obra trae un campo que no conoce."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class BaseFields(_RequestModel):
    """Datos propios de la obra. Solo el título: es obligatorio, y puede ir vacío."""

    title: str = ""


class EnrichItem(_RequestModel):
    """Obra para `/enrich`. Necesita al menos un identificador."""

    item_id: str
    doi: Optional[str] = None
    isbn: Optional[str] = None
    base_fields: BaseFields = BaseFields()


class ResolveItem(_RequestModel):
    """Obra para `/resolve`. El título no puede estar vacío."""

    item_id: str
    title: str
    authors: tuple[str, ...] = ()
    year: Optional[int] = None


# ----------------------------------------------------------------------
# Contrato HTTP: salida
# ----------------------------------------------------------------------

class _ResponseModel(BaseModel):
    """
    Solo declara los campos que se usan e ignora los demás: AIRA puede agregar campos.

    Los que pueden venir en `null` no tienen valor por defecto, porque AIRA los envía siempre. Si uno
    falta, el contrato cambió y se informa, en lugar de tomarlo por un dato vacío.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")


class WorkMetadata(_ResponseModel):
    """Datos de una obra (`metadata` de `/enrich`)."""

    title: str
    authors: tuple[str, ...]
    year: Optional[int]
    publication_date: Optional[str]
    document_type: Optional[str]
    language: Optional[str]
    journal: Optional[str]
    publisher: Optional[str]
    volume: Optional[str]
    issue: Optional[str]
    pages: Optional[str]
    abstract: Optional[str]
    extent: Optional[str]
    doi: Optional[str]
    isbn: Optional[str]
    issn: Optional[str]


class EnrichedItem(_ResponseModel):
    """Respuesta de `/enrich` para una obra. Con `NOT_FOUND` y `ERROR`, `metadata` repite lo enviado."""

    item_id: str
    enrichment_status: Literal["ENRICHED", "PARTIAL", "NOT_FOUND", "ERROR"]
    sources_matched: tuple[str, ...]
    sources_failed: tuple[str, ...]
    metadata: WorkMetadata


class WorkCandidate(_ResponseModel):
    """Obra de un catálogo que se parece a la buscada."""

    doi: Optional[str]
    isbn: Optional[str]
    openalex_id: Optional[str]
    title: str
    authors: tuple[str, ...]
    year: Optional[int]
    journal: Optional[str]
    type: Optional[str]
    source: str
    title_score: float  # parecido entre los títulos: no es la probabilidad de que sea la misma obra
    author_match: bool
    year_diff: Optional[int]  # None: falta alguno de los dos años


class ResolvedItem(_ResponseModel):
    """Respuesta de `/resolve` para una obra."""

    item_id: str
    status: Literal["MATCHED", "AMBIGUOUS", "NOT_FOUND", "ERROR"]
    match: Optional[WorkCandidate]
    candidates: tuple[WorkCandidate, ...]
    sources_failed: tuple[str, ...]


class _EnrichResponse(_ResponseModel):
    items: tuple[EnrichedItem, ...]


class _ResolveResponse(_ResponseModel):
    items: tuple[ResolvedItem, ...]


_Response = TypeVar("_Response", _EnrichResponse, _ResolveResponse)


class AiraClient:
    """
    Cliente HTTP de AIRA. Se cierra con `aclose()` o usándolo como `async with`.

    La URL llega por parámetro. Si falta, el primer pedido lanza `ServiceNotConfigured` sin llamar al
    servicio: así el error ocurre dentro del manejo de errores de quien lo usa.
    """

    service: ClassVar[str] = "aira"
    label: ClassVar[str] = "AIRA"
    enrich_endpoint: ClassVar[str] = "/api/v2/pipeline/enrich"
    resolve_endpoint: ClassVar[str] = "/api/v2/pipeline/resolve"

    def __init__(self, base_url: Optional[str] = None, *, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self._session = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT))

    async def aclose(self) -> None:
        """Cierra la sesión HTTP y sus conexiones."""
        await self._session.aclose()

    async def __aenter__(self) -> "AiraClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def enrich(self, items: Sequence[EnrichItem]) -> list[EnrichedItem]:
        """Datos de obras con identificador, en el orden de `items`. Excepciones: ver `_post`."""
        response = await self._post(self.enrich_endpoint, items, _EnrichResponse)
        return self._in_request_order(items, response.items)

    async def resolve(self, items: Sequence[ResolveItem]) -> list[ResolvedItem]:
        """Obras parecidas por título, autores y año, en el orden de `items`. Excepciones: ver `_post`."""
        response = await self._post(self.resolve_endpoint, items, _ResolveResponse)
        return self._in_request_order(items, response.items)

    async def _post(
        self, endpoint: str, items: Sequence[_RequestModel], response_model: type[_Response],
    ) -> _Response:
        """
        Envía `items` en un solo request y valida la respuesta.

        Raises:
            ServiceNotConfigured: si falta la URL.
            ServiceUnavailable: si AIRA no responde (`ServiceTimeout` si venció la espera).
            RequestRejected: si rechaza la solicitud (422). Una sola obra inválida la rechaza entera.
            ProtocolMismatch: si la ruta no existe o la respuesta no tiene la forma esperada.
            ServiceFailed: si falla por un error interno (500).
        """
        if not self.base_url:
            raise ServiceNotConfigured(self.service, "Falta la URL de AIRA: definí AIRA_API_URL en el entorno.")

        payload = {"items": [item.model_dump(mode="json", exclude_none=True) for item in items]}
        with network_errors(self.service, self.label):
            response = await self._session.post(f"{self.base_url}{endpoint}", json=payload)

        if not response.is_success:
            raise error_for_response(self.service, response, f"Error de AIRA en {endpoint}")
        try:
            # También cubre un cuerpo que no es JSON
            return response_model.model_validate_json(response.content)
        except ValidationError as exc:
            raise ProtocolMismatch(
                self.service,
                f"La respuesta de AIRA en {endpoint} no tiene la forma esperada ({exc.error_count()} errores).",
                http_status=response.status_code,
                detail=str(exc),
            ) from exc

    def _in_request_order(self, items: Sequence[_RequestModel], results: Sequence) -> list:
        """
        Resultados en el orden de lo pedido, uno por obra.

        Se relacionan por `item_id` y no por posición: un corrimiento le daría a una obra los datos de
        otra. Los `item_id` de `items` MUST ser únicos.
        """
        sent = [item.item_id for item in items]
        by_id = {result.item_id: result for result in results}
        if len(set(sent)) != len(sent):
            raise ValueError("Los item_id de una solicitud a AIRA tienen que ser únicos.")
        if len(results) != len(sent) or by_id.keys() != set(sent):
            raise ProtocolMismatch(
                self.service,
                f"AIRA no devolvió un resultado por obra: se enviaron {len(sent)} y volvieron {len(results)}.",
                detail=f"Sin respuesta: {sorted(set(sent) - by_id.keys())[:5]}. "
                       f"No pedidas: {sorted(by_id.keys() - set(sent))[:5]}.",
            )
        return [by_id[item_id] for item_id in sent]


# ----------------------------------------------------------------------
# Enriquecedor
# ----------------------------------------------------------------------

Identifier = Literal["doi", "isbn"]


@dataclass(frozen=True)
class WorkRecord:
    """
    Obra a consultar. Un texto vacío es un dato que falta.

    `record_id` lo elige quien llama, vuelve en el resultado y MUST ser único entre los registros.
    """

    record_id: str
    title: str = ""
    doi: str = ""
    isbn: str = ""
    authors: tuple[str, ...] = ()
    year: Optional[int] = None

    def identifiers(self) -> dict[Identifier, str]:
        """Identificadores con valor, en el orden en que se consultan."""
        values: dict[Identifier, str] = {"doi": self.doi.strip(), "isbn": self.isbn.strip()}
        return {name: value for name, value in values.items() if value}


@dataclass(frozen=True)
class ConfirmedMetadata:
    """
    Resultado de buscar una obra por su DOI o su ISBN.

    Attributes:
        status:     `confirmed`; `partial` si la encontró pero falló algún catálogo; `not_found`;
                    `error` si no se sabe si existe; `no_identifier` si no se consultó.
        metadata:   solo con `confirmed` y `partial`. AIRA completa con lo enviado lo que ningún
                    catálogo informa, así que en los otros estados no confirma nada.
        identifier: el último que se consultó.
    """

    record_id: str
    status: Literal["confirmed", "partial", "not_found", "error", "no_identifier"]
    metadata: Optional[WorkMetadata] = None
    identifier: Optional[Identifier] = None
    sources_matched: tuple[str, ...] = ()
    sources_failed: tuple[str, ...] = ()


@dataclass(frozen=True)
class MatchSuggestion:
    """
    Obras parecidas a la buscada, para que las evalúe un revisor.

    No tiene `metadata` a propósito: ni siquiera `matched` garantiza que sea la misma obra.

    Attributes:
        status:     `matched`, `ambiguous`, `not_found`, `error` (puede traer candidatos) o
                    `not_searched` si no tiene título.
        candidates: del más al menos parecido. Si AIRA eligió uno (`matched`), es el primero.
    """

    record_id: str
    status: Literal["matched", "ambiguous", "not_found", "error", "not_searched"]
    candidates: tuple[WorkCandidate, ...] = ()
    sources_failed: tuple[str, ...] = ()

    @property
    def best(self) -> Optional[WorkCandidate]:
        """El candidato más parecido, si hay alguno."""
        return self.candidates[0] if self.candidates else None


_CONFIRMED_STATUS = {"ENRICHED": "confirmed", "PARTIAL": "partial", "NOT_FOUND": "not_found", "ERROR": "error"}
_SUGGESTION_STATUS = {"MATCHED": "matched", "AMBIGUOUS": "ambiguous", "NOT_FOUND": "not_found", "ERROR": "error"}

_Item = TypeVar("_Item")


class AiraEnricher:
    """
    Consulta obras en AIRA por tandas, de a una por vez: las simultáneas compartirían el mismo cupo.

    `enrich` y `suggest` son generadores: entregan los resultados de cada tanda al terminarla, para
    que quien llama pueda guardarlos. Si una tanda falla, la excepción del cliente escapa y las
    anteriores ya se entregaron.
    """

    def __init__(self, client: AiraClient) -> None:
        self._client = client

    async def enrich(self, records: Sequence[WorkRecord]) -> AsyncIterator[list[ConfirmedMetadata]]:
        """
        Datos confirmados de cada registro, por tandas (`/enrich`).

        Busca por DOI; si no hay, o ningún catálogo lo tiene, por ISBN. Nunca envía los dos juntos:
        AIRA mezclaría los datos de un capítulo con los de su libro. Los registros sin identificador
        no se envían y se entregan primero.
        """
        _check_unique(records)
        without = [ConfirmedMetadata(r.record_id, "no_identifier") for r in records if not r.identifiers()]
        if without:
            yield without
        for batch in _batches([r for r in records if r.identifiers()], ENRICH_BATCH_SIZE):
            yield await self._enrich_batch(batch)

    async def enrich_by_doi(self, doi: str, title: str = "") -> ConfirmedMetadata:
        """Datos confirmados de una sola obra, por su DOI."""
        return await self._enrich_one(WorkRecord("1", title=title, doi=doi))

    async def enrich_by_isbn(self, isbn: str, title: str = "") -> ConfirmedMetadata:
        """Datos confirmados de una sola obra, por su ISBN."""
        return await self._enrich_one(WorkRecord("1", title=title, isbn=isbn))

    async def suggest(self, records: Sequence[WorkRecord]) -> AsyncIterator[list[MatchSuggestion]]:
        """
        Obras parecidas a cada registro, por tandas (`/resolve`).

        Los registros sin título no se envían y se entregan primero. Sin autores o sin año, AIRA nunca
        da `matched`, pero igual devuelve candidatos.
        """
        _check_unique(records)
        without = [MatchSuggestion(r.record_id, "not_searched") for r in records if not r.title.strip()]
        if without:
            yield without
        for batch in _batches([r for r in records if r.title.strip()], RESOLVE_BATCH_SIZE):
            items = [
                ResolveItem(item_id=r.record_id, title=r.title.strip(), authors=r.authors, year=r.year) for r in batch
            ]
            yield [_suggestion(result) for result in await self._client.resolve(items)]

    async def _enrich_one(self, record: WorkRecord) -> ConfirmedMetadata:
        async for (result,) in self.enrich([record]):
            return result
        raise AssertionError("`enrich` siempre entrega un resultado por registro")

    async def _enrich_batch(self, batch: Sequence[WorkRecord]) -> list[ConfirmedMetadata]:
        """Primer identificador de cada registro y, para los DOI que ningún catálogo tiene, el ISBN."""
        results = await self._enrich_by([(record, next(iter(record.identifiers()))) for record in batch])
        fallback = [
            (record, "isbn") for record in batch
            if results[record.record_id].status == "not_found"
            and results[record.record_id].identifier == "doi"
            and "isbn" in record.identifiers()
        ]
        if fallback:
            results |= await self._enrich_by(fallback)
        return [results[record.record_id] for record in batch]

    async def _enrich_by(self, lookups: Sequence[tuple[WorkRecord, Identifier]]) -> dict[str, ConfirmedMetadata]:
        """Un request a `/enrich`, con un solo identificador por registro."""
        items = [
            EnrichItem(
                item_id=record.record_id,
                base_fields=BaseFields(title=record.title.strip()),
                **{identifier: record.identifiers()[identifier]},
            )
            for record, identifier in lookups
        ]
        return {
            result.item_id: _confirmed(result, identifier)
            for result, (_, identifier) in zip(await self._client.enrich(items), lookups, strict=True)
        }


def _confirmed(item: EnrichedItem, identifier: Identifier) -> ConfirmedMetadata:
    found = item.enrichment_status in ("ENRICHED", "PARTIAL")
    return ConfirmedMetadata(
        record_id=item.item_id,
        status=_CONFIRMED_STATUS[item.enrichment_status],
        metadata=item.metadata if found else None,
        identifier=identifier,
        sources_matched=item.sources_matched,
        sources_failed=item.sources_failed,
    )


def _suggestion(item: ResolvedItem) -> MatchSuggestion:
    others = sorted((c for c in item.candidates if c != item.match), key=_similarity_order)
    return MatchSuggestion(
        record_id=item.item_id,
        status=_SUGGESTION_STATUS[item.status],
        candidates=tuple(([item.match] if item.match else []) + others),
        sources_failed=item.sources_failed,
    )


def _similarity_order(candidate: WorkCandidate) -> tuple[bool, float, float]:
    """Primero los que comparten autor, después por parecido del título y por cercanía del año."""
    year_diff = float("inf") if candidate.year_diff is None else abs(candidate.year_diff)
    return (not candidate.author_match, -candidate.title_score, year_diff)


def _check_unique(records: Sequence[WorkRecord]) -> None:
    if len({record.record_id for record in records}) != len(records):
        raise ValueError("Los record_id tienen que ser únicos: relacionan cada obra con su resultado.")


def _batches(items: Sequence[_Item], size: int) -> Iterator[Sequence[_Item]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]
