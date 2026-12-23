"""
Las rutas que el pipeline calcula desde `__file__` apuntan a la raíz del repo.

Varios módulos encuentran la raíz subiendo directorios desde su propio archivo. Si el paquete se
mueve de nivel (spec 016: `core/` → `packages/bulk_import/`) y nadie ajusta esos cálculos, el
pipeline no encuentra los prompts o escribe los runs fuera de la raíz sin avisar. La raíz se
reconoce por `langgraph.json`.
"""

from pathlib import Path

import pytest

from packages.bulk_import.clients import dspace_import_client
from packages.bulk_import.utils import config, prompt_loader

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_repo_root_fixture_is_the_repository_root():
    assert (REPO_ROOT / "langgraph.json").is_file()


def test_config_project_root_is_the_repository_root():
    assert Path(config.PROJECT_ROOT) == REPO_ROOT


def test_agent_prompts_dir_is_at_the_repository_root():
    assert prompt_loader.AGENT_PROMPTS_DIR == REPO_ROOT / "agent_prompts"
    assert prompt_loader.AGENT_PROMPTS_DIR.is_dir()


def test_dspace_import_client_reads_the_root_env_file():
    assert Path(dspace_import_client._ENV_PATH) == REPO_ROOT / ".env"
