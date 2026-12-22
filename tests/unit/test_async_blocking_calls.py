"""
Ningún `async def` de `core` hace I/O bloqueante sin `await`.

Una función `async def` corre en el event loop del proceso. Si adentro llama a
un cliente síncrono (MinIO, `httpx.post`, `requests`, `time.sleep`), congela el
loop mientras espera: en el worker-pipeline de la plataforma eso frena los
heartbeats de Procrastinate y `detect_orphan_runs` marca el run como
`interrupted` aunque siga vivo (bug de `pdf_ingest_node`, corregido haciéndolo
`def`: los nodos síncronos LangGraph los corre en un thread pool).

El test recorre el AST de `core/` y busca, dentro de cada `async def`, llamadas
a funciones bloqueantes conocidas que no estén dentro de un `await`. Si una es
legítima (por ejemplo, ya se ejecuta con `asyncio.to_thread`), agregarla a
`ALLOWED` con el motivo.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

CORE_DIR = Path(__file__).resolve().parents[2] / "core"
IGNORED_FILES = {"graph_plan.py"}  # experimento fuera del pipeline (AGENTS.md)

# Llamadas por nombre completo (módulo.función)
BLOCKING_QUALIFIED = {
    "time.sleep",
    "requests.get", "requests.post", "requests.put", "requests.patch", "requests.delete", "requests.request",
    "httpx.get", "httpx.post", "httpx.put", "httpx.patch", "httpx.delete", "httpx.request", "httpx.stream",
    "subprocess.run", "subprocess.call", "subprocess.check_output",
    "urllib.request.urlopen",
}
# Métodos de clientes síncronos (MinIO SDK, sesiones de requests, clientes JWT propios)
BLOCKING_METHODS = {
    "get_object", "fget_object", "put_object", "fput_object", "list_objects", "bucket_exists", "stat_object",
}

# (archivo relativo a core/, función) → motivo
ALLOWED: dict[tuple[str, str], str] = {}

pytestmark = pytest.mark.unit


def _qualified_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


class _BlockingCallFinder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.found: list[tuple[int, str]] = []

    def visit_Await(self, node: ast.Await) -> None:
        return  # lo que está dentro de un await no bloquea el loop

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return  # una función anidada se analiza aparte (puede ir a un thread)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return  # por ejemplo, asyncio.to_thread(lambda: ...)

    def visit_Call(self, node: ast.Call) -> None:
        name = _qualified_name(node.func)
        if name:
            method = name.rsplit(".", 1)[-1]
            if name in BLOCKING_QUALIFIED or ("." in name and method in BLOCKING_METHODS):
                self.found.append((node.lineno, name))
        self.generic_visit(node)


def _blocking_calls_in_async_functions() -> list[str]:
    problems: list[str] = []
    for path in sorted(CORE_DIR.rglob("*.py")):
        if path.name in IGNORED_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = str(path.relative_to(CORE_DIR))
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef) or (relative, node.name) in ALLOWED:
                continue
            finder = _BlockingCallFinder()
            for statement in node.body:
                finder.visit(statement)
            problems += [f"core/{relative}:{line} {node.name}() llama a {call} sin await" for line, call in finder.found]
    return problems


def test_async_functions_in_core_do_not_block_the_event_loop():
    problems = _blocking_calls_in_async_functions()
    assert not problems, "I/O bloqueante dentro de async def (usar def, asyncio.to_thread o un cliente async):\n" + "\n".join(problems)


def test_the_detector_finds_the_original_pdf_ingest_bug(tmp_path, monkeypatch):
    """El detector reconoce el patrón que tenía pdf_ingest_node."""
    fake_core = tmp_path / "core"
    fake_core.mkdir()
    (fake_core / "node.py").write_text(
        "import httpx\n"
        "async def pdf_ingest_node(state):\n"
        "    response = minio_client.get_object('b', 'x')\n"
        "    httpx.post('http://x', timeout=120)\n"
        "    await asyncio.to_thread(minio_client.get_object, 'b', 'y')\n"
        "    await asyncio.to_thread(lambda: httpx.post('http://y'))\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "CORE_DIR", fake_core)
    problems = _blocking_calls_in_async_functions()
    assert [p.split(" llama a ")[1] for p in problems] == ["minio_client.get_object sin await", "httpx.post sin await"]

