"""
conftest.py de la raíz: hace importable el proyecto y apaga las trazas de LangSmith en los tests.

Imports: pytest agrega este directorio a `sys.path`, así que funciona `from packages.bulk_import.graph import ...`.

Trazas: el `.env` activa LangSmith y `packages.bulk_import.utils.config` lo carga al importarse, así que cada corrida
de tests consumía la cuota mensual de trazas. Acá se definen las variables en `false` antes de ese
`load_dotenv()`, que no pisa las que ya existen. Los evals las conservan como estén configuradas,
porque su medición depende de LangSmith.
"""

import os
from pathlib import Path

import pytest
from dotenv import dotenv_values
from langsmith.utils import get_env_var

_ROOT = Path(__file__).parent
_TRACING_VARS = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2")
_EVAL_MARKERS = ("eval", "llm_eval", "langsmith")

# Valores del usuario (el entorno tiene prioridad sobre el `.env`), para devolvérselos a los evals
_dotenv = dotenv_values(_ROOT / ".env")
_USER_TRACING = {name: os.environ.get(name) or _dotenv.get(name) for name in _TRACING_VARS}
_NO_TRACING = dict.fromkeys(_TRACING_VARS, "false")


def _set_tracing(values: dict[str, str | None]) -> None:
    for name, value in values.items():
        if value is None:  # sin definir no es lo mismo que "false": taparía a las otras variables
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    get_env_var.cache_clear()  # langsmith cachea las variables de entorno


_set_tracing(_NO_TRACING)


def _is_eval(item: pytest.Item) -> bool:
    return (
        any(item.get_closest_marker(name) for name in _EVAL_MARKERS)
        or (_ROOT / "tests" / "evals") in item.path.parents
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item):
    """Reactiva las trazas solo mientras corre un eval (incluye el setup de sus fixtures)."""
    if not _is_eval(item):
        return (yield)
    _set_tracing(_USER_TRACING)
    try:
        return (yield)
    finally:
        _set_tracing(_NO_TRACING)
