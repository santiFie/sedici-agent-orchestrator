"""
Modelos de datos comunes para el mapeo de columnas de crosswalk.
"""

from typing import Optional
from pydantic import BaseModel, Field as PydanticField


class CrosswalkColumnMapping(BaseModel):
    """
    Mapeo de una columna CSV origen a un campo destino (genérico o SEDICI/DSpace).

    No tiene `required`: el pipeline siempre lo guarda en false, para que crosswalk no descarte
    filas con la celda vacía (D18 y D20 de H6).
    """

    left: str = PydanticField(
        description=(
            "Nombre exacto de la cabecera CSV origen. "
            "Soporta concatenación ('ColA+ColB') y wildcard ('author*')."
        )
    )
    replace: str = PydanticField(
        description="Nombre del campo destino (ej: 'title', 'sedici.creator.person[es]')."
    )
    default: Optional[str] = PydanticField(
        default="",
        description="Cadena vacía. No usar textos de relleno ('Desconocido', 's/f'): ocultan datos faltantes.",
    )
    filter: str = PydanticField(
        default="trim",
        description="Filtro a aplicar al valor: 'trim', 'lowercase', 'trim|lowercase' o ''.",
    )
