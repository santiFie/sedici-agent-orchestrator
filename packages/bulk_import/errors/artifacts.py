"""
Artefactos internos que no se pueden leer.

Un artefacto interno es un archivo que escribió el propio pipeline (un config de
crosswalk, un CSV intermedio del workspace) o que mantiene el proyecto (el
catálogo `custom_regexes.json`). Si existe una ruta pero el archivo falta, no se
puede parsear o no tiene la estructura esperada, es una invariante rota: el paso
que lo escribió o lo validó no hizo su trabajo.

Los helpers lanzan `ArtifactReadError` en lugar de devolver un valor vacío, que
haría seguir al pipeline con datos incompletos y sin avisar. El clasificador
`classify_artifact` (`packages/bulk_import/errors/classifiers.py`) la traduce a un error fatal
(`CONFIG_UNREADABLE` o `CSV_UNREADABLE`), así que el lote termina con una
finalización registrada y no con una excepción suelta.

Este módulo no importa nada del pipeline: lo pueden usar los helpers de
cualquier nodo sin crear ciclos.
"""

from __future__ import annotations

from typing import Literal

ArtifactKind = Literal["config", "csv"]


class ArtifactReadError(Exception):
    """
    Un artefacto interno no se pudo leer o no tiene la estructura esperada.

    Attributes:
        path:   ruta del artefacto.
        kind:   "config" (JSON de configuración) o "csv".
        detail: causa legible (archivo inexistente, JSON inválido, estructura inesperada…).
    """

    def __init__(self, path: str, kind: ArtifactKind, detail: str) -> None:
        self.path = path
        self.kind = kind
        self.detail = detail
        super().__init__(f"No se pudo leer el {kind} '{path}': {detail}")
