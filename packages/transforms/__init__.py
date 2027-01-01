"""
Transformaciones locales de los datos de una importación (specs 017 y 021).

Acá va la lógica que no habla con servicios y se puede testear offline: generación del SAF, reglas
de separación de autores y temas, y corrección de metadatos por repositorio.

Frontera: este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`,
`packages.platform` ni `apps` (`tests/unit/test_package_boundaries.py`).
"""
