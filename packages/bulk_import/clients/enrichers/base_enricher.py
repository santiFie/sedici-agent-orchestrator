"""
Clase base abstracta para todos los enriquecedores de metadatos académicos.

Define el contrato que cumplen CrossrefEnricher, OpenAlexEnricher,
DOINegotiationEnricher y OpenLibraryEnricher. El nodo de enriquecimiento
trabaja contra esta interfaz, no contra implementaciones concretas.

Los enriquecedores son async (`httpx.AsyncClient`): el nodo de enriquecimiento
consulta varias filas a la vez sin bloquear el event loop. Cada instancia tiene
su propio cliente HTTP, que se cierra con `aclose()`.
"""

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from packages.bulk_import.errors.transient import is_transient

logger = logging.getLogger(__name__)

# Tope de la espera pedida por `Retry-After`: un proveedor que pide minutos no
# tiene que frenar el lote entero; después del tope se prueba igual y, si sigue
# saturado, el reintento se agota y la fila sigue sin enriquecer.
MAX_RETRY_AFTER_SECONDS = 30.0

_BACKOFF = wait_exponential(multiplier=1, min=2, max=10)


def retry_after_seconds(exc: Optional[BaseException]) -> Optional[float]:
    """
    Segundos que el servidor pidió esperar con `Retry-After`, si es una respuesta 429/503.

    El header puede ser un número de segundos o una fecha HTTP.
    """
    response = getattr(exc, "response", None)
    if response is None or response.status_code not in (429, 503):
        return None
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _wait(retry_state: RetryCallState) -> float:
    """Espera entre intentos: lo que pide `Retry-After` (con tope) o el backoff exponencial."""
    requested = retry_after_seconds(retry_state.outcome.exception() if retry_state.outcome else None)
    if requested is not None:
        return min(requested, MAX_RETRY_AFTER_SECONDS)
    return _BACKOFF(retry_state)


def retry_transient(func):
    """
    Reintenta un GET async solo ante errores transitorios (`is_transient`): corte de
    red, timeout, 408/429/502/503/504. Un 400, 401, 403 o 500 no se reintenta: repetir
    el mismo pedido da el mismo resultado y solo gasta tiempo del lote (H5).
    Respeta `Retry-After` en 429/503.
    """
    return retry(
        retry=retry_if_exception(is_transient),
        stop=stop_after_attempt(3),
        wait=_wait,
        reraise=True,
    )(func)


class BaseEnricherError(Exception):
    """Excepción base para errores de enriquecimiento."""
    pass


class EnricherServiceError(BaseEnricherError):
    """
    No se pudo consultar al proveedor: red, timeout, HTTP de error o respuesta ilegible.

    Es distinto de "no encontrado", que los enriquecedores informan con `{}`: un servicio
    caído no dice nada sobre si el identificador es válido (D21 de H6).
    """

    def __init__(self, provider: str, detail: object) -> None:
        super().__init__(f"{provider} no pudo responder la consulta: {detail}")
        self.provider = provider


class BaseEnricher(ABC):
    """
    Contrato para proveedores de enriquecimiento de metadatos.

    Cada subclase implementa las estrategias de consulta que soporta
    (DOI, título, ISSN, ISBN) y expone los resultados normalizados
    vía ``parse_response`` + ``map_to_csv_columns``.

    Las consultas devuelven ``{}`` si el proveedor respondió que no tiene el
    ítem, y lanzan ``EnricherServiceError`` si no se lo pudo consultar.
    """

    # ------------------------------------------------------------------
    # Mapeo de clave interna → nombre de columna SEDICI/Dublin Core.
    # Las claves del schema interno (parse_response) que no aparezcan
    # aquí se omiten silenciosamente del CSV resultante.
    # ------------------------------------------------------------------
    SEDICI_COLUMN_MAP: dict[str, str] = {
        "title":            "dc.title",
        "authors":          "sedici.creator.person",
        "year":             "dc.date.issued",
        "doi":              "sedici.identifier.other",
        "type":             "dc.type",
        "journal":          "sedici.relation.journalTitle",
        "issn":             "sedici.identifier.issn",
        "abstract_es":      "dc.abstract[es]",
        "abstract_en":      "dc.abstract[en]",
        "pages":            "dc.format.extent",
        "language":         "dc.language",
        "subjects":         "sedici.subject.materias",
        "publisher":        "dc.publisher",
        "volume_and_issue": "sedici.relation.journalVolumeAndIssue",
        "isbn":             "sedici.identifier.isbn",
        # open_access y citations: omitidos intencionalmente
    }

    GENERIC_COLUMN_MAP: dict[str, str] = {
        "title":            "title",
        "authors":          "author",
        "year":             "date",
        "doi":              "doi",
        "type":             "type",
        "journal":          "citation",
        "issn":             "issn",
        "abstract_es":      "description",
        "abstract_en":      "description",
        "subjects":         "subject",
        "isbn":             "isbn",
    }

    def __init__(self, base_url: str, timeout: int = 15) -> None:
        self.base_url = base_url
        self._timeout = timeout
        # `follow_redirects` mantiene el comportamiento de `requests`, que sigue las redirecciones en GET
        self._session = httpx.AsyncClient(
            headers={
                "User-Agent": f"BulkImportPipeline/1.0",
                "Accept": "application/json",
            },
            timeout=timeout,
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        """Cierra el cliente HTTP y sus conexiones."""
        await self._session.aclose()

    # ------------------------------------------------------------------
    # Propiedad obligatoria: nombre legible del enriquecedor
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Nombre legible del proveedor (ej. 'Crossref', 'OpenAlex')."""
        ...

    # ------------------------------------------------------------------
    # Estrategias de consulta (cada subclase implementa las que aplica)
    # ------------------------------------------------------------------

    async def enrich_by_doi(self, doi: str, schema: str = "sedici") -> dict:
        """Enriquecer a partir de un DOI. Devuelve {} si no soportado."""
        return {}

    async def enrich_by_title(self, title: str, schema: str = "sedici") -> dict:
        """Enriquecer a partir de un título. Devuelve {} si no soportado."""
        return {}

    async def enrich_by_issn(self, issn: str, schema: str = "sedici") -> dict:
        """Enriquecer a partir de un ISSN. Devuelve {} si no soportado."""
        return {}

    async def enrich_by_isbn(self, isbn: str, schema: str = "sedici") -> dict:
        """Enriquecer a partir de un ISBN. Devuelve {} si no soportado."""
        return {}

    # ------------------------------------------------------------------
    # Parsing y mapeo a columnas CSV (separación de responsabilidades)
    # ------------------------------------------------------------------

    @abstractmethod
    def parse_response(self, data: Any) -> dict:
        """
        Normaliza la respuesta cruda de la API a un schema interno común.

        Devuelve un dict con claves normalizadas como:
        title, authors, year, publisher, issn, type, abstract, journal, etc.
        """
        ...

    def map_to_csv_columns(self, parsed: dict) -> dict:
        """
        Transforma el schema interno normalizado al formato de columnas SEDICI.

        Utiliza ``SEDICI_COLUMN_MAP`` para traducir cada clave interna
        (ej. ``authors``) al nombre de metadato SEDICI correspondiente
        (ej. ``sedici.creator.person``). Las claves internas sin mapeo
        (``open_access``, ``citations``, etc.) se omiten del resultado.
        Los valores vacíos o nulos también se omiten para no generar
        columnas vacías en el CSV.
        """
        return {
            self.SEDICI_COLUMN_MAP[k]: v
            for k, v in parsed.items()
            if k in self.SEDICI_COLUMN_MAP and v not in (None, "")
        }

    def map_to_generic_columns(self, parsed: dict) -> dict:
        """
        Transforma el schema interno normalizado al formato de columnas genéricas.

        Utiliza ``GENERIC_COLUMN_MAP`` para traducir cada clave interna
        (ej. ``authors``) al nombre de columna genérica entendida por el Deduplicador
        (ej. ``author``).
        """
        return {
            self.GENERIC_COLUMN_MAP[k]: v
            for k, v in parsed.items()
            if k in self.GENERIC_COLUMN_MAP and v not in (None, "")
        }

    def map_by_schema(self, parsed: dict, schema: str = "sedici") -> dict:
        """Mapea según el esquema destino ('sedici' o 'generic')."""
        if schema == "generic":
            return self.map_to_generic_columns(parsed)
        return self.map_to_csv_columns(parsed)

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    async def get_status(self) -> dict:
        """Verificar disponibilidad de la API."""
        try:
            response = await self._session.get(self.base_url)
            return {
                "available": response.status_code < 500,
                "status_code": response.status_code,
                "provider": self.provider_name,
            }
        except Exception as exc:
            logger.error("Error verificando estado de %s: %s", self.provider_name, exc)
            return {
                "available": False,
                "status_code": None,
                "provider": self.provider_name,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # HTTP con reintentos
    # ------------------------------------------------------------------

    @retry_transient
    async def _get(self, url: str, **kwargs) -> dict:
        """GET con reintentos ante errores transitorios. Devuelve dict (JSON) o {} en 404."""
        response = await self._session.get(url, **kwargs)
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        return response.json()

    # ------------------------------------------------------------------
    # Utilidades comunes
    # ------------------------------------------------------------------

    def _create_enriched_base(self) -> dict:
        """Estructura base para datos enriquecidos."""
        return {
            "source": self.provider_name,
            "enriched_at": datetime.now().isoformat(),
        }

    def _handle_error(self, error: Exception, context: str = "") -> dict:
        """Manejar errores de forma consistente."""
        error_msg = f"Error en {self.provider_name}"
        if context:
            error_msg += f" ({context})"
        logger.error("%s: %s", error_msg, error)
        return {
            **self._create_enriched_base(),
            "error": error_msg,
            "success": False,
        }
