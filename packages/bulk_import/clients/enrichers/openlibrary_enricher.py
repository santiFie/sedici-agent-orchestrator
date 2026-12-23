"""
Enriquecedor de LIBROS por ISBN vía OpenLibrary API.

Cierra el hueco que ningún otro enriquecedor cubre: libros sin DOI
(frecuentes en bibliografía de tesis, ej. clásicos en español). OpenAlex
no busca por ISBN y Crossref solo tiene libros que ya traen DOI.

Rol acotado: solo metadata bibliográfica. No resuelve DOI ni descarga
PDFs (los libros casi nunca son OA).

API: https://openlibrary.org/dev/docs/api/books
"""

import logging
import re
from typing import Any

import httpx

from packages.bulk_import.clients.enrichers.base_enricher import BaseEnricher, BaseEnricherError, EnricherServiceError

logger = logging.getLogger(__name__)

_YEAR_RE = re.compile(r"(\d{4})")


def _normalize_isbn(isbn: str) -> str:
    """Deja solo dígitos y X (ISBN-10 puede terminar en X)."""
    return re.sub(r"[^0-9Xx]", "", isbn or "").upper()


class OpenLibraryEnricherError(BaseEnricherError):
    """Excepción lanzada ante errores con OpenLibrary."""
    pass


class OpenLibraryEnricher(BaseEnricher):
    """Cliente ISBN → metadata bibliográfica de libros."""

    def __init__(self, timeout: int = 10) -> None:
        super().__init__(base_url="https://openlibrary.org", timeout=timeout)
        self._session.headers.update({
            "User-Agent": "BulkImportPipeline/1.0 (book metadata via OpenLibrary)",
        })

    @property
    def provider_name(self) -> str:
        return "OpenLibrary"

    async def enrich_by_isbn(self, isbn: str, schema: str = "sedici") -> dict:
        """
        Consulta la API de OpenLibrary a partir de un ISBN y retorna los
        metadatos parseados en el schema configurado.

        Raises:
            EnricherServiceError: si no se pudo consultar a OpenLibrary.
        """
        norm = _normalize_isbn(isbn)
        if not norm:
            return {}

        url = f"{self.base_url}/api/books"
        params = {"bibkeys": f"ISBN:{norm}", "format": "json", "jscmd": "data"}
        try:
            response = await self._session.get(url, params=params)
            if response.status_code == 404:
                logger.debug("[OpenLibrary] ISBN %s no encontrado (404)", norm)
                return {}
            response.raise_for_status()
            payload = response.json()
            entry = payload.get(f"ISBN:{norm}")
            if not entry:
                logger.debug("[OpenLibrary] ISBN %s no encontrado", norm)
                return {}
        except (httpx.HTTPError, ValueError) as exc:  # ValueError: la respuesta no es JSON
            logger.warning("[OpenLibrary] Error para ISBN %s: %s", norm, exc)
            raise EnricherServiceError(self.provider_name, exc) from exc

        parsed = self.parse_response(entry)
        parsed["isbn"] = norm
        return self.map_by_schema(parsed, schema)

    def parse_response(self, data: Any) -> dict:
        """Normaliza la respuesta de OpenLibrary al schema interno."""
        entry = data if isinstance(data, dict) else {}

        title = entry.get("title") or ""
        subtitle = entry.get("subtitle")
        if subtitle:
            title = f"{title}: {subtitle}"

        authors = [
            a.get("name")
            for a in (entry.get("authors") or [])
            if a.get("name")
        ]

        publishers = [
            p.get("name")
            for p in (entry.get("publishers") or [])
            if p.get("name")
        ]

        year = None
        m = _YEAR_RE.search(entry.get("publish_date") or "")
        if m:
            year = int(m.group(1))

        subjects = [
            s.get("name")
            for s in (entry.get("subjects") or [])
            if s.get("name")
        ]

        pages = entry.get("number_of_pages")

        return {
            "title": title or None,
            "authors": " || ".join(authors),
            "publisher": publishers[0] if publishers else None,
            "year": str(year) if year is not None else "",
            "pages": str(pages) if pages else None,
            "subjects": ", ".join(subjects[:10]),
            "type": "Libro",
        }
