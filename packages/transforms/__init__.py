"""
Transformaciones locales de los datos de una importación (spec 017).

Acá va la lógica que no habla con servicios y se puede testear offline: generación del SAF,
separación de autores y temas, enriquecimiento de un DataFrame (spec 021).

Frontera: este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`,
`packages.platform` ni `apps` (`tests/unit/test_package_boundaries.py`).
"""
