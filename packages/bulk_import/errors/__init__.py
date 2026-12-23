"""
Manejo de errores del pipeline (H4): contrato, catálogo, escalamiento y revisión.

El paquete no reexporta nada a propósito: `packages.bulk_import.state` importa
`packages.bulk_import.errors.contract`, y un `__init__` que importara `packages.bulk_import.errors.report`
(que a su vez importa `packages.bulk_import.state`) crearía un ciclo. Importar siempre desde
el submódulo: `from packages.bulk_import.errors.report import build_error, report`.

Plan y decisiones: docs/manejo_errores/plan_implementacion_h4.md.
"""
