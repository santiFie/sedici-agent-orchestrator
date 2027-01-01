"""
Errores de las transformaciones locales.

Cada excepción pública de este módulo MUST tener un code en `TRANSFORM_CODES`
(`packages/bulk_import/errors/service_codes.py`).
"""

from __future__ import annotations


class SafGenerationError(Exception):
    """
    No se pudo generar el paquete SAF por un problema de los datos, de los archivos o del disco.

    El mensaje es para el operador: nombra el ítem y el archivo cuando el problema es de uno.
    """


class CsvReadError(Exception):
    """
    Un CSV no se puede leer: no existe, está vacío, no es UTF-8 o tiene una fila con celdas de más.

    Attributes:
        path: ruta del CSV.
    """

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        super().__init__(message)
