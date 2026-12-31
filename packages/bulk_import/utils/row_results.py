"""
Resultados por fila de un nodo que consulta un servicio por tandas (spec 019, D7).

Un archivo JSONL en el workspace: la primera línea es el hash del CSV de entrada y las demás, el
resultado de una fila, identificada por su posición. Cumple tres funciones:

  - **Reanudación:** el nodo agrega cada tanda al terminarla. Si vuelve a correr con el mismo CSV
    (reintento, "reintentar más tarde", caída del proceso), no repite las filas ya resueltas.
  - **Traspaso:** el `PreDedupSanitizer` lo lee para armar `pending_to_review.csv`.
  - **Auditoría:** queda de dónde salió cada dato, también lo que no se aplicó.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Mapping

logger = logging.getLogger(__name__)

RowResults = dict[int, dict[str, Any]]


def fingerprint_of(content: bytes) -> str:
    """Identifica un CSV por su contenido."""
    return hashlib.sha256(content).hexdigest()


class RowResultStore:
    """Lee y escribe el archivo. Los métodos son síncronos: desde un nodo async, con `asyncio.to_thread`."""

    def __init__(self, path: str) -> None:
        self.path = path

    def load(self, fingerprint: str) -> RowResults:
        """
        Filas guardadas para ese CSV, o vacío si el archivo es de otro.

        Reconoce el CSV por su contenido original y también por el que dejó el nodo (`mark_output`).
        """
        lines = self._read_lines()
        known = {line[key] for line in lines for key in ("input", "output") if key in line}
        return self._rows(lines) if fingerprint in known else {}

    def start(self, fingerprint: str, results: Mapping[int, dict[str, Any]]) -> None:
        """Empieza el archivo de nuevo, con las filas que se reutilizan."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"input": fingerprint}) + "\n")
        self.append(results)

    def append(self, results: Mapping[int, dict[str, Any]]) -> None:
        """Agrega el resultado de una tanda."""
        with open(self.path, "a", encoding="utf-8") as fh:
            for position, result in results.items():
                fh.write(json.dumps({"row": position, **result}, ensure_ascii=False) + "\n")

    def mark_output(self, fingerprint: str) -> None:
        """
        Registra el CSV que deja el nodo, si escribe sobre su entrada.

        Se llama antes de escribirlo: si el proceso muere después, la próxima corrida lo reconoce y no
        vuelve a consultar.
        """
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"output": fingerprint}) + "\n")

    @staticmethod
    def _rows(lines: list[dict[str, Any]]) -> RowResults:
        return {line["row"]: {k: v for k, v in line.items() if k != "row"} for line in lines if "row" in line}

    def _read_lines(self) -> list[dict[str, Any]]:
        """Líneas válidas hasta la primera ilegible (una escritura cortada deja la última a medias)."""
        lines: list[dict[str, Any]] = []
        try:
            with open(self.path, encoding="utf-8") as fh:
                for text in fh:
                    entry = json.loads(text)
                    if not isinstance(entry, dict):
                        raise ValueError("la línea no es un objeto JSON")
                    lines.append(entry)
        except FileNotFoundError:
            pass
        except ValueError as exc:  # incluye JSONDecodeError y UnicodeDecodeError
            logger.warning("[RowResults] '%s' es ilegible desde la línea %d: %s", self.path, len(lines) + 1, exc)
        return lines
