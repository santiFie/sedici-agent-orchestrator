# `packages/transforms`

Transformaciones locales de los datos de una importación: lógica que no habla con servicios y se
puede usar y probar sin el grafo.

| Módulo | Qué hace | Quién lo usa |
|---|---|---|
| `saf.py` | `write_saf(csv_path, output_dir)`: genera el paquete SAF que importa DSpace | `GenerateSafToImport` |
| `separators.py` | Reglas de los separadores de autores y temas: muestras, candidatos y evaluación | `source_to_generic/`. La elección con LLM y las revisiones siguen ahí |
| `metadata_corrections/` | Correcciones del CSV en formato SEDICI, por repositorio de origen | `MetadataCorrections` |
| `csv_text.py` | `read_csv_text(path)`: lee un CSV sin cambiar sus valores | `saf.py` y `MetadataCorrections` |
| `errors.py` | Excepciones del paquete | Los clasificadores del grafo |

La interfaz completa está en `specs/021-local-transforms/contracts/transforms.md`.

## Leer los CSV como texto

Con las opciones por defecto, pandas cambia los datos: `2024` pasa a `2024.0` si falta un año,
`01234567` pierde el cero, `true` pasa a `True` y `NA` se borra. Por eso se leen con `read_csv_text`. Los
correctores reciben un DataFrame de textos, donde un valor ausente es `""`.

## Agregar un corrector

1. Crear un módulo en `metadata_corrections/` con una subclase de `MetadataCorrector` que implemente
   `_apply_specific_corrections(df)`. Las normalizaciones de separadores e idioma ya se aplican antes.
2. Registrarla con `@register_corrector("<source_name>")`.
3. Importarla en `metadata_corrections/__init__.py`: sin ese import no se registra.

## Frontera

Este paquete no importa `langgraph`, `langchain*`, `packages.bulk_import`, `packages.platform`
ni `apps`. Puede importar la biblioteca estándar, librerías de terceros y `packages.csv_rules`.
Lo verifica `tests/unit/test_package_boundaries.py`.

## Errores

Una excepción pública de este paquete MUST tener un code del catálogo en `TRANSFORM_CODES`
(`packages/bulk_import/errors/service_codes.py`); si no, falla
`tests/unit/errors/test_service_codes.py`. Solo se lanza por fallas previstas de los datos o del disco:
un bug tiene que escapar con su excepción original.
