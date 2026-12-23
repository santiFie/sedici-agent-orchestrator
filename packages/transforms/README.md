# `packages/transforms`

Transformaciones locales de los datos de una importación: lógica que no habla con servicios y
se puede testear offline. La spec 021 trae la generación del SAF, la separación de autores y
temas y el `DataFrameEnricher` desde `packages/bulk_import/`. La spec 017 deja solo el
esqueleto.

## Frontera

Este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`, `packages.platform`
ni `apps`. Puede importar la biblioteca estándar, librerías de terceros y `packages.csv_rules`.
Lo verifica `tests/unit/test_package_boundaries.py`.

## Errores

Una excepción pública de este paquete MUST tener un code del catálogo en alguna tabla de
`packages/bulk_import/errors/service_codes.py`; si no, falla
`tests/unit/errors/test_service_codes.py`.
