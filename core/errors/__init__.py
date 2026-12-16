"""
Manejo de errores del pipeline (H4): contrato, catálogo, escalamiento y revisión.

El paquete no reexporta nada a propósito: `core.state` importa
`core.errors.contract`, y un `__init__` que importara `core.errors.report`
(que a su vez importa `core.state`) crearía un ciclo. Importar siempre desde
el submódulo: `from core.errors.report import build_error, report`.

Plan y decisiones: docs/manejo_errores/plan_implementacion_h4.md.
"""
