"""
`packages/clients` y `packages/transforms` no dependen del grafo ni de la plataforma (spec 017, D7).

Se verifica en un proceso aparte, con `sys.modules` limpio: importar todos los módulos de los
dos paquetes no tiene que cargar LangGraph, LangChain, el pipeline, la plataforma ni las apps.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_FORBIDDEN = ("langgraph", "langchain", "packages.bulk_import", "packages.platform", "apps")


def test_service_packages_do_not_import_the_graph_or_the_platform():
    code = (
        "import importlib, pkgutil, sys\n"
        "import packages.clients, packages.transforms\n"
        "for package in (packages.clients, packages.transforms):\n"
        "    for info in pkgutil.walk_packages(package.__path__, prefix=package.__name__ + '.'):\n"
        "        importlib.import_module(info.name)\n"
        f"forbidden = {_FORBIDDEN!r}\n"
        "bad = sorted(m for m in sys.modules if any(m == f or m.startswith(f + '.') or "
        "(f == 'langchain' and m.startswith('langchain')) for f in forbidden))\n"
        "print(','.join(bad))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "", f"Módulos prohibidos cargados: {result.stdout.strip()}"


def test_packages_and_apps_do_not_import_the_mcps():
    """El pipeline y la plataforma corren sin `mcps/` (spec 020, D11). También mira los imports diferidos."""
    pattern = re.compile(r"^\s*(from|import)\s+mcps\b", re.MULTILINE)
    offenders = [
        str(path.relative_to(ROOT))
        for package in ("packages", "apps")
        for path in (ROOT / package).rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
